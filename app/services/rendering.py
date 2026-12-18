"""Render approved templates with rights-cleared assets into per-ratio images."""

from __future__ import annotations

import io
import uuid
from typing import Any

from PIL import Image
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.audit import audit
from app.core.errors import Conflict, NotFound, ValidationFailed
from app.core.security import sha256_hex
from app.domain.states import AssetClearance, AssetStatus, ClaimStatus, RevisionState
from app.models import Asset, BackgroundJob, Claim, Revision, TemplateVersion
from app.models.base import utcnow
from app.render.engine import render, strip_and_encode
from app.services.policy import Report, check_asset, validate_revision
from app.storage.base import get_storage
from app.workers.registry import create_job, emit

PLATFORM_RATIO = {"instagram": "4:5", "x": "16:9", "facebook": "1:1"}


def validate_fields(schema: dict, fields: dict[str, Any]) -> dict[str, Any]:
    spec = (schema or {}).get("fields", {})
    errors, clean = [], {}
    for name, rule in spec.items():
        val = fields.get(name)
        if val in (None, ""):
            if rule.get("required"):
                errors.append({"field": name, "msg": "required"})
            clean[name] = None
            continue
        if rule.get("type") == "integer":
            try:
                val = int(val)
            except (TypeError, ValueError):
                errors.append({"field": name, "msg": "must be an integer"})
                continue
        else:
            val = str(val)
            if rule.get("max_length") and len(val) > rule["max_length"]:
                errors.append({"field": name, "msg": f"longer than {rule['max_length']}"})
                continue
        clean[name] = val
    unknown = set(fields) - set(spec)
    if unknown:
        errors.append({"field": sorted(unknown), "msg": "unknown fields"})
    if errors:
        raise ValidationFailed("Template fields are invalid.", code="TEMPLATE_FIELDS_INVALID", details=errors)
    return clean


def auto_fields(db: Session, rev: Revision) -> dict[str, Any] | None:
    """Template fields derived strictly from the revision's verified claims."""
    tv_id = next((v.template_version_id for v in rev.variants if v.template_version_id), None)
    tv = db.get(TemplateVersion, tv_id) if tv_id else None
    if not tv:
        return None
    ids = [uuid.UUID(str(r["claim_id"])) for r in rev.claim_refs or []]
    claims = list(db.scalars(select(Claim).where(Claim.id.in_(ids)))) if ids else []
    spec = (tv.field_schema or {}).get("fields", {})
    fields: dict[str, Any] = {}
    for c in claims:
        v = c.value_json or {}
        if c.claim_type == "score":
            fields.update(home=v.get("home"), away=v.get("away"), home_score=v.get("home_score"),
                          away_score=v.get("away_score"), status=v.get("status"), competition=v.get("competition"))
        elif c.claim_type == "fixture":
            fields.update(home=v.get("home"), away=v.get("away"), kickoff=v.get("kickoff"), venue=v.get("venue"))
        elif c.claim_type == "transfer" and "player" in v:
            fields.update(player=v.get("player"), to=v.get("to"), **{"from": v.get("from")})
            if c.status == ClaimStatus.rumor:
                fields["label"] = "RUMOUR"
    if "headline" in spec:
        fields["headline"] = rev.headline
        if "rumor" in (rev.labels or []):
            fields["label"] = "RUMOUR"
    fields = {k: v for k, v in fields.items() if k in spec}
    try:
        return validate_fields(tv.field_schema, fields)
    except ValidationFailed:
        return None


def enqueue_render(db: Session, rev: Revision, template_version_id: uuid.UUID, fields: dict[str, Any],
                   asset_ids: list[uuid.UUID], ratios: list[str] | None,
                   requested_by: uuid.UUID | None) -> BackgroundJob:
    tv = db.get(TemplateVersion, template_version_id)
    if not tv:
        raise NotFound("Template version not found.")
    clean = validate_fields(tv.field_schema, fields)
    available = (tv.render_config or {}).get("ratios", {})
    ratios = ratios or sorted({PLATFORM_RATIO.get(v.platform, "1:1") for v in rev.variants})
    bad = [r for r in ratios if r not in available]
    if bad:
        raise ValidationFailed(f"Template does not support ratios {bad}.", code="RATIO_UNSUPPORTED")
    report = Report()
    for aid in asset_ids:
        check_asset(db.get(Asset, aid), None, report, str(aid))
    if not report.ok:
        raise ValidationFailed("Input assets are not usable.", code="ASSET_RIGHTS",
                               details=[i.as_dict() for i in report.issues])
    job = create_job(db, "render", entity_type="revision", entity_id=rev.id, requested_by=requested_by)
    emit(db, "revision.render", {"job_id": job.id, "revision_id": rev.id, "template_version_id": tv.id,
                                 "fields": clean, "asset_ids": [str(a) for a in asset_ids], "ratios": ratios})
    return job


def run_render(db: Session, payload: dict) -> dict:
    from app.services.editorial import get_brand

    rev = db.get(Revision, uuid.UUID(payload["revision_id"]))
    tv = db.get(TemplateVersion, uuid.UUID(payload["template_version_id"]))
    if not rev or not tv:
        raise NotFound("Revision or template version vanished.")
    brand = get_brand(db)
    brand_ctx = {"name": brand.name, "colors": brand.colors, "font_family": brand.font_family,
                 "handle": brand.handle}
    storage = get_storage()
    inputs, images, expiry = [], {}, None
    for i, aid in enumerate(payload.get("asset_ids") or []):
        a = db.get(Asset, uuid.UUID(aid))
        rep = Report()
        check_asset(a, None, rep, aid)
        if not rep.ok:
            raise Conflict("Input asset rights changed before rendering.", code="ASSET_RIGHTS")
        data = storage.get(a.object_key)
        if data is None:
            raise Conflict("Input asset bytes are missing.", code="ASSET_MISSING")
        images[f"image{i}"] = data
        inputs.append({"id": aid, "hash": a.hash})
        if a.expires_at and (expiry is None or a.expires_at < expiry):
            expiry = a.expires_at
    out: dict[str, str] = {}
    for ratio in payload["ratios"]:
        w, h = tv.render_config["ratios"][ratio]
        png = render(tv.render_config, payload["fields"], brand_ctx, (w, h), images)
        out[ratio] = store_render(db, rev, tv, ratio, png, inputs, expiry,
                                  {"renderer": "server", "fields": payload["fields"]})
    return {"assets": out, "attached_to_revision": attach_renders(db, rev, tv, out)}


def store_render(db: Session, rev: Revision, tv: TemplateVersion, ratio: str, png: bytes,
                 inputs: list[dict], expiry, provenance: dict) -> str:
    """Store one rendered card as a rights-cleared, owned asset (identical bytes are reused)."""
    digest = sha256_hex(png)
    key = f"renders/{rev.id}/{ratio.replace(':', 'x')}-{digest[:16]}.png"
    get_storage().put(key, png, "image/png")
    img = Image.open(io.BytesIO(png))
    existing = db.scalar(select(Asset).where(Asset.object_key == key))
    if existing:
        return str(existing.id)
    asset = Asset(
        kind="render", object_key=key, hash=digest, mime="image/png", size_bytes=len(png),
        width=img.width, height=img.height, status=AssetStatus.ready, clearance=AssetClearance.cleared,
        rights_scope={"license": "owned", "commercial": True, "inputs": inputs}, expires_at=expiry,
        provenance={"template_version_id": str(tv.id), "template_version": tv.version, "input_assets": inputs,
                    "revision_id": str(rev.id), "rendered_at": utcnow().isoformat(), **provenance},
    )
    db.add(asset)
    db.flush()
    return str(asset.id)


def attach_renders(db: Session, rev: Revision, tv: TemplateVersion, out: dict[str, str]) -> bool:
    """Give each platform version the render in its own ratio. Submitted revisions are immutable."""
    if rev.state != RevisionState.draft:
        return False
    for v in rev.variants:
        ratio = PLATFORM_RATIO.get(v.platform, "1:1")
        v.media_asset_ids = [out.get(ratio) or next(iter(out.values()))]
        v.template_version_id = tv.id
    db.flush()
    rev.validation = validate_revision(db, rev).as_dict()
    return True


# Card sizes Studio sends (the platform sizes the server renderer uses too).
CARD_SIZES = {"1:1": (1080, 1080), "4:5": (1080, 1350), "16:9": (1600, 900)}
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def save_studio_card(db: Session, rev: Revision, template_version_id: uuid.UUID, fields: dict[str, Any],
                     asset_ids: list[uuid.UUID], images: dict[str, bytes], user_id: uuid.UUID) -> dict:
    """Attach the card designed in Studio (captured in the browser) as the post image.

    The bytes are checked (PNG signature, exact platform size, size limit), re-encoded without
    metadata, and only allowed when every photo used in the card is rights-cleared.
    """
    from app.config import settings

    if rev.state != RevisionState.draft:
        raise Conflict(f"Revision is {rev.state}; start a new revision to change its image.", code="INVALID_STATE")
    tv = db.get(TemplateVersion, template_version_id)
    if not tv:
        raise NotFound("Template version not found.")
    if not images:
        raise ValidationFailed("Send at least one image.", code="CARD_MISSING")
    report, inputs, expiry = Report(), [], None
    for aid in asset_ids:
        a = db.get(Asset, aid)
        check_asset(a, None, report, str(aid))
        if a:
            inputs.append({"id": str(aid), "hash": a.hash})
            if a.expires_at and (expiry is None or a.expires_at < expiry):
                expiry = a.expires_at
    if not report.ok:
        raise ValidationFailed("Photos in the card are not usable.", code="ASSET_RIGHTS",
                               details=[i.as_dict() for i in report.issues])
    clean: dict[str, bytes] = {}
    for ratio, data in images.items():
        size = CARD_SIZES.get(ratio)
        if not size:
            raise ValidationFailed(f"Unsupported ratio {ratio}.", code="RATIO_UNSUPPORTED")
        if len(data) > settings.max_upload_bytes or not data.startswith(_PNG_MAGIC):
            raise ValidationFailed(f"The {ratio} card is not a valid PNG.", code="CARD_INVALID")
        try:
            img = Image.open(io.BytesIO(data))
            img.verify()
            img = Image.open(io.BytesIO(data))
        except Exception as e:
            raise ValidationFailed(f"The {ratio} card is not a valid PNG.", code="CARD_INVALID") from e
        if img.size != size:
            raise ValidationFailed(f"The {ratio} card must be {size[0]}x{size[1]}, got {img.width}x{img.height}.",
                                   code="CARD_SIZE")
        clean[ratio] = strip_and_encode(img)
    out = {ratio: store_render(db, rev, tv, ratio, png, inputs, expiry,
                               {"renderer": "studio", "fields": fields, "captured_by": str(user_id)})
           for ratio, png in clean.items()}
    attached = attach_renders(db, rev, tv, out)
    audit(db, actor_id=user_id, action="revision.card_saved", entity_type="revision", entity_id=rev.id,
          summary={"ratios": sorted(out), "template_version_id": str(tv.id)})
    return {"assets": out, "attached_to_revision": attached}


# --- automated drafts: the app's own card designs --------------------------------------------

def _claim_json(c: Claim) -> dict[str, Any]:
    return {"id": str(c.id), "fact_key": c.fact_key, "claim_type": c.claim_type, "value_json": c.value_json or {},
            "status": c.status, "confidence": c.confidence, "contradiction": c.contradiction, "label": c.label,
            "decided_by": str(c.decided_by) if c.decided_by else None, "decision_reason": None, "version": 1,
            "evidence": []}


def _card_brand(db: Session) -> dict[str, Any]:
    from app.services.editorial import get_brand

    b = get_brand(db)
    c = b.colors or {}
    # "paper" is only written by Brand Settings' card colours (see the web app's toBrand).
    colours = ({"ink": c["primary"], "accent": c["accent"], "paper": c["paper"]}
               if c.get("paper") and c.get("primary") and c.get("accent") else None)
    return {"name": b.name, "colours": colours}


def draw_automated_card(db: Session, revision_id: uuid.UUID) -> dict:
    """Give an automated draft the card a person would get in Studio (the SportFlux designs).

    Raises :class:`app.render.studio.CardError` when the card can't be drawn."""
    from app.models import Draft, Story, Template
    from app.render import studio

    rev = db.get(Revision, revision_id)
    if not rev or rev.state != RevisionState.draft or rev.author_id is not None:
        return {"skipped": "revision is no longer an untouched generated draft"}
    draft = db.get(Draft, rev.draft_id)
    story = db.get(Story, draft.story_id)
    claims = db.scalars(select(Claim).where(Claim.story_id == story.id)).all()
    ratios = sorted({PLATFORM_RATIO.get(v.platform, "1:1") for v in rev.variants})
    template_id, fields, images = studio.draw_cards(
        {"created_at": story.created_at.isoformat(), "claims": [_claim_json(c) for c in claims]},
        rev.headline, _card_brand(db), ratios)
    tmpl = db.scalar(select(Template).where(Template.slug == f"{template_id}_v1"))
    if not tmpl or not tmpl.versions:
        raise studio.CardError(f"The {template_id} design has no template on the server.")
    tv = tmpl.versions[-1]
    clean = {r: strip_and_encode(Image.open(io.BytesIO(png))) for r, png in images.items()}
    out = {r: store_render(db, rev, tv, r, png, [], None, {"renderer": "studio-auto", "fields": fields})
           for r, png in clean.items()}
    draft.template_id = tmpl.id
    attached = attach_renders(db, rev, tv, out)
    audit(db, actor_id=None, action="revision.card_saved", entity_type="revision", entity_id=rev.id,
          summary={"ratios": sorted(out), "template_version_id": str(tv.id), "template": tmpl.slug,
                   "automated": True})
    return {"assets": out, "template": tmpl.slug, "attached_to_revision": attached}
