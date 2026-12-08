from __future__ import annotations

import io
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response
from PIL import Image, UnidentifiedImageError
from sqlalchemy import select

from app.api.deps import DB, get_or_404, require
from app.config import settings
from app.core.audit import audit
from app.core.errors import Conflict, Forbidden, NotFound, ValidationFailed, version_conflict
from app.core.pagination import paginate
from app.core.rbac import P
from app.core.security import sha256_hex, verify_url_params
from app.domain.states import AssetClearance, AssetStatus
from app.models import Asset, Template, TemplateVersion, User
from app.render.engine import strip_and_encode
from app.schemas import AssetCreated, AssetFinalizeIn, AssetIn, AssetOut, AssetPatch, Page, TemplateIn, TemplateOut
from app.storage.base import LocalStorage, get_storage

router = APIRouter(tags=["templates & assets"])

MAGIC = {"image/png": b"\x89PNG\r\n\x1a\n", "image/jpeg": b"\xff\xd8\xff"}


# --- templates ---------------------------------------------------------------------------------

@router.get("/templates", response_model=list[TemplateOut])
def list_templates(db: DB, _: Annotated[User, Depends(require(P.assets_read))], category: str | None = None):
    q = select(Template).order_by(Template.slug)
    if category:
        q = q.where(Template.category == category)
    return db.scalars(q).all()


@router.post("/templates", response_model=TemplateOut, status_code=201)
def create_template_version(body: TemplateIn, db: DB, user: Annotated[User, Depends(require(P.templates_write))]):
    """Creates the template, or a new immutable version if the slug exists."""
    if not (body.render_config.get("layout") or body.render_config.get("html")):
        raise ValidationFailed("render_config needs a 'layout' (pillow) or 'html' (playwright).")
    if not body.render_config.get("ratios"):
        raise ValidationFailed("render_config.ratios is required, e.g. {'1:1': [1080, 1080]}.")
    if "fields" not in body.field_schema:
        raise ValidationFailed("field_schema.fields is required.")
    tmpl = db.scalar(select(Template).where(Template.slug == body.slug))
    if not tmpl:
        tmpl = Template(slug=body.slug, name=body.name, category=body.category)
        db.add(tmpl)
        db.flush()
    tmpl.latest_version += 1
    tmpl.name = body.name
    tv = TemplateVersion(template_id=tmpl.id, version=tmpl.latest_version, field_schema=body.field_schema,
                         render_config=body.render_config, created_by=user.id)
    db.add(tv)
    audit(db, actor_id=user.id, action="template.version_created", entity_type="template", entity_id=tmpl.id,
          summary={"slug": tmpl.slug, "version": tv.version})
    db.commit()
    db.refresh(tmpl)
    return tmpl


# --- assets ------------------------------------------------------------------------------------

@router.get("/assets", response_model=Page[AssetOut])
def list_assets(db: DB, _: Annotated[User, Depends(require(P.assets_read))], limit: int | None = None,
                cursor: str | None = None, kind: str | None = None, clearance: str | None = None):
    q = select(Asset)
    if kind:
        q = q.where(Asset.kind == kind)
    if clearance:
        q = q.where(Asset.clearance == clearance)
    rows, nxt = paginate(db, q, Asset, limit, cursor)
    storage = get_storage()
    items = []
    for a in rows:
        out = AssetOut.model_validate(a)
        if a.status == AssetStatus.ready:
            out.preview_url = storage.signed_get_url(a.object_key, ttl=900)
        items.append(out)
    return Page(items=items, next_cursor=nxt)


@router.get("/assets/{asset_id}")
def get_asset(asset_id: uuid.UUID, db: DB, _: Annotated[User, Depends(require(P.assets_read))]):
    a = get_or_404(db, Asset, asset_id, "Asset")
    url = get_storage().signed_get_url(a.object_key, ttl=300) if a.status == AssetStatus.ready else None
    return {"asset": AssetOut.model_validate(a).model_dump(mode="json"), "preview_url": url}


@router.post("/assets", response_model=AssetCreated, status_code=201)
def register_asset(body: AssetIn, db: DB, user: Annotated[User, Depends(require(P.assets_write))]):
    if body.size_bytes > settings.max_upload_bytes:
        raise ValidationFailed(f"Max upload is {settings.max_upload_bytes} bytes.", code="ASSET_TOO_LARGE")
    ext = "png" if body.mime == "image/png" else "jpg"
    key = f"uploads/{uuid.uuid4().hex}.{ext}"
    a = Asset(kind=body.kind, object_key=key, mime=body.mime, size_bytes=body.size_bytes, alt_text=body.alt_text,
              credit=body.credit, rights_scope=body.rights_scope, expires_at=body.expires_at, uploaded_by=user.id,
              provenance={"filename": body.filename, "uploaded_by": str(user.id)})
    db.add(a)
    db.flush()
    audit(db, actor_id=user.id, action="asset.registered", entity_type="asset", entity_id=a.id,
          summary={"mime": body.mime, "rights_scope": body.rights_scope})
    db.commit()
    return AssetCreated(asset=AssetOut.model_validate(a), upload_url=get_storage().signed_put_url(key, body.mime),
                        upload_headers={"Content-Type": body.mime})


@router.patch("/assets/{asset_id}", response_model=AssetOut)
def patch_asset(asset_id: uuid.UUID, body: AssetPatch, db: DB,
                user: Annotated[User, Depends(require(P.assets_write))]):
    """Edit an image's details and rights. Clearing it needs a licence, a rights holder and commercial use."""
    a = get_or_404(db, Asset, asset_id, "Asset")
    if a.kind == "render":
        raise Conflict("Rendered cards are generated; their rights follow the template and inputs.",
                       code="INVALID_STATE")
    if a.status != AssetStatus.ready:
        raise Conflict("Finish the upload first.", code="INVALID_STATE")
    if body.expected_version != a.version:
        raise version_conflict("Asset")
    changes = body.model_dump(exclude_unset=True, exclude={"expected_version"})
    if "rights_scope" in changes:
        a.rights_scope = {**(a.rights_scope or {}), **(changes.pop("rights_scope") or {})}
    for k in ("alt_text", "credit", "expires_at"):
        if k in changes:
            setattr(a, k, changes.pop(k))
    if "clearance" in changes:
        clearance = changes.pop("clearance")
        scope = a.rights_scope or {}
        if clearance == "cleared" and not (scope.get("license") and scope.get("commercial") is True
                                           and scope.get("holder")):
            raise ValidationFailed("Clearance needs rights_scope.license, holder and commercial=true.",
                                   code="RIGHTS_INCOMPLETE")
        a.clearance = AssetClearance(clearance)
    a.version += 1
    audit(db, actor_id=user.id, action="asset.updated", entity_type="asset", entity_id=a.id,
          summary={"changed": sorted(body.model_dump(exclude_unset=True, exclude={"expected_version"})),
                   "clearance": a.clearance})
    db.commit()
    return a


def scan_for_malware(data: bytes) -> str:
    """Hook for an AV scanner (e.g. clamd). Returns 'clean', 'infected' or 'not_configured'."""
    return "not_configured"


@router.post("/assets/{asset_id}/finalize", response_model=AssetOut)
def finalize_asset(asset_id: uuid.UUID, body: AssetFinalizeIn, db: DB,
                   user: Annotated[User, Depends(require(P.assets_write))]):
    a = get_or_404(db, Asset, asset_id, "Asset")
    if a.status != AssetStatus.pending_upload:
        raise Conflict("Asset is already finalized.", code="INVALID_STATE")
    storage = get_storage()
    data = storage.get(a.object_key)
    if not data:
        raise Conflict("Upload not found; PUT the file to the upload URL first.", code="UPLOAD_MISSING")
    if len(data) > settings.max_upload_bytes:
        storage.delete(a.object_key)
        raise ValidationFailed("File too large.", code="ASSET_TOO_LARGE")
    if not data.startswith(MAGIC[a.mime]):
        storage.delete(a.object_key)
        raise ValidationFailed("File signature does not match its declared type.", code="ASSET_SIGNATURE_MISMATCH")
    try:
        img = Image.open(io.BytesIO(data))
        img.verify()
        img = Image.open(io.BytesIO(data))
        if img.width * img.height > 40_000_000:
            raise ValidationFailed("Image dimensions too large.", code="ASSET_TOO_LARGE")
    except (UnidentifiedImageError, OSError, SyntaxError) as e:
        storage.delete(a.object_key)
        raise ValidationFailed("File is not a valid image.", code="ASSET_INVALID") from e
    scan = scan_for_malware(data)
    if scan == "infected":
        a.status = AssetStatus.quarantined
        db.commit()
        raise ValidationFailed("File failed malware scanning.", code="ASSET_INFECTED")
    if a.mime == "image/png":  # strip metadata (EXIF/text chunks); JPEGs re-encoded likewise
        clean = strip_and_encode(img)
    else:
        buf = io.BytesIO()
        Image.open(io.BytesIO(data)).convert("RGB").save(buf, format="JPEG", quality=92)
        clean = buf.getvalue()
    storage.put(a.object_key, clean, a.mime)
    scope = a.rights_scope or {}
    if body.clearance == "cleared" and not (scope.get("license") and scope.get("commercial") is True
                                            and scope.get("holder")):
        raise ValidationFailed("Clearance needs rights_scope.license, holder and commercial=true.",
                               code="RIGHTS_INCOMPLETE")
    a.hash, a.size_bytes, a.width, a.height = sha256_hex(clean), len(clean), img.width, img.height
    a.status = AssetStatus.ready
    a.clearance = AssetClearance(body.clearance)
    a.provenance = {**(a.provenance or {}), "malware_scan": scan, "metadata_stripped": True}
    a.version += 1
    audit(db, actor_id=user.id, action="asset.finalized", entity_type="asset", entity_id=a.id,
          summary={"clearance": a.clearance, "hash": a.hash})
    db.commit()
    return a


# --- signed media (local storage backend only) ------------------------------------------------------

def _local() -> LocalStorage:
    s = get_storage()
    if not isinstance(s, LocalStorage):
        raise NotFound("Not found.")
    return s


@router.get("/media/{key:path}", include_in_schema=False)
def get_media(key: str, exp: int = Query(...), sig: str = Query(...)):
    if not verify_url_params(key, exp, sig, "GET"):
        raise Forbidden("Link expired or invalid.")
    data = _local().get(key)
    if data is None:
        raise NotFound("Not found.")
    mime = "image/png" if key.endswith(".png") else "image/jpeg"
    return Response(data, media_type=mime, headers={"Cache-Control": "private, max-age=300"})


@router.put("/media/{key:path}", include_in_schema=False, status_code=204)
async def put_media(key: str, request: Request, exp: int = Query(...), sig: str = Query(...)):
    if not verify_url_params(key, exp, sig, "PUT"):
        raise Forbidden("Link expired or invalid.")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > settings.max_upload_bytes:
            raise ValidationFailed("File too large.", code="ASSET_TOO_LARGE")
    _local().put(key, bytes(body), request.headers.get("content-type", "application/octet-stream"))
    return Response(status_code=204)
