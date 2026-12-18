from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select

from app.api.deps import DB, get_or_404, require
from app.core.audit import audit
from app.core.errors import AppError, BadRequest, Conflict, ValidationFailed, version_conflict
from app.core.pagination import paginate
from app.core.rbac import P
from app.core.secrets import SecretError, validate_ref
from app.domain.states import SourceKind, StoryState
from app.ingest.adapters import AdapterError, get_adapter
from app.models import Source, SourceItem, Story, StoryItem, User, XAccount
from app.schemas import JobAccepted, ManualItemIn, Page, SourceIn, SourceItemOut, SourceOut, SourcePatch
from app.services.ingestion import submit_manual_item
from app.workers.registry import create_job, emit, relay_after_commit

router = APIRouter(tags=["sources"])


def _out(s: Source) -> SourceOut:
    o = SourceOut.model_validate(s)
    o.has_secret = bool(s.secret_ref)
    return o


def _items_out(db, rows: list[SourceItem]) -> list[SourceItemOut]:
    """Items with the active story each belongs to (one query for the whole page)."""
    ids = [r.id for r in rows]
    story_of = dict(db.execute(
        select(StoryItem.item_id, StoryItem.story_id).join(Story, Story.id == StoryItem.story_id)
        .where(StoryItem.item_id.in_(ids), Story.state != StoryState.merged)).all()) if ids else {}
    out = []
    for r in rows:
        o = SourceItemOut.model_validate(r)
        o.story_id = story_of.get(r.id)
        out.append(o)
    return out


def _check_secret(ref: str | None) -> None:
    try:
        validate_ref(ref)
    except SecretError as e:
        raise ValidationFailed(str(e), code="SECRET_REF_INVALID") from e


@router.get("/sources", response_model=Page[SourceOut])
def list_sources(db: DB, _: Annotated[User, Depends(require(P.sources_read))], limit: int | None = None,
                 cursor: str | None = None, kind: str | None = None, sport_id: uuid.UUID | None = None,
                 enabled: bool | None = None):
    q = select(Source)
    if kind:
        q = q.where(Source.kind == kind)
    if sport_id:
        q = q.where(Source.sport_id == sport_id)
    if enabled is not None:
        q = q.where(Source.enabled.is_(enabled))
    rows, nxt = paginate(db, q, Source, limit, cursor)
    return Page(items=[_out(s) for s in rows], next_cursor=nxt)


@router.post("/sources", response_model=SourceOut, status_code=201)
def create_source(body: SourceIn, db: DB, user: Annotated[User, Depends(require(P.sources_write))]):
    _check_secret(body.secret_ref)
    if body.kind != "manual" and not body.endpoint:
        raise ValidationFailed("endpoint is required for rss and licensed_api sources.")
    if body.endpoint and not (body.endpoint.startswith("https://") or body.endpoint.startswith("http://")
                              or body.endpoint.startswith("fixture://")):
        raise ValidationFailed("endpoint must be an http(s) URL.")
    s = Source(**body.model_dump(exclude={"rights_policy"}), rights_policy=body.rights_policy.model_dump())
    db.add(s)
    db.flush()
    audit(db, actor_id=user.id, action="source.created", entity_type="source", entity_id=s.id,
          summary={"name": s.name, "kind": s.kind, "endpoint": s.endpoint})
    db.commit()
    return _out(s)


@router.get("/sources/{source_id}", response_model=SourceOut)
def get_source(source_id: uuid.UUID, db: DB, _: Annotated[User, Depends(require(P.sources_read))]):
    return _out(get_or_404(db, Source, source_id, "Source"))


@router.patch("/sources/{source_id}", response_model=SourceOut)
def patch_source(source_id: uuid.UUID, body: SourcePatch, db: DB,
                 user: Annotated[User, Depends(require(P.sources_write))]):
    s = get_or_404(db, Source, source_id, "Source")
    if body.expected_version != s.version:
        raise version_conflict("Source")
    changes = body.model_dump(exclude_unset=True, exclude={"expected_version"})
    if "secret_ref" in changes:
        _check_secret(changes["secret_ref"])
    before = {k: getattr(s, k) for k in changes if k != "secret_ref"}
    for k, v in changes.items():
        setattr(s, k, v.model_dump() if hasattr(v, "model_dump") else v)
    if "rights_policy" in changes and body.rights_policy:
        s.rights_policy = body.rights_policy.model_dump()
    s.version += 1
    audit(db, actor_id=user.id, action="source.updated", entity_type="source", entity_id=s.id,
          summary={"before": before, "changed": sorted(changes)})
    db.commit()
    return _out(s)


@router.post("/sources/{source_id}/test")
def test_source(source_id: uuid.UUID, db: DB, user: Annotated[User, Depends(require(P.sources_write))]):
    s = get_or_404(db, Source, source_id, "Source")
    try:
        result = get_adapter(db, s).test()
    except AdapterError as e:
        result = {"ok": False, "error": str(e)}  # adapters never include secrets in messages
    audit(db, actor_id=user.id, action="source.tested", entity_type="source", entity_id=s.id,
          summary={"ok": result.get("ok")})
    db.commit()
    return result


@router.post("/sources/{source_id}/sync", response_model=JobAccepted, status_code=202)
def sync_source(source_id: uuid.UUID, db: DB, user: Annotated[User, Depends(require(P.sources_write))]):
    s = get_or_404(db, Source, source_id, "Source")
    if s.kind == "manual":
        raise BadRequest("Manual sources are not synced.", code="SOURCE_NOT_SYNCABLE")
    if s.kind == SourceKind.x:
        return _sync_x_account(db, s, user)
    job = create_job(db, "source_sync", entity_type="source", entity_id=s.id, requested_by=user.id)
    emit(db, "source.sync", {"job_id": job.id, "source_id": s.id})
    db.commit()
    relay_after_commit()
    return JobAccepted(job_id=job.id)


def _sync_x_account(db, s: Source, user: User) -> JobAccepted:
    """"Sync now" on an X account: verify it on X first if it hasn't been (one user lookup), then
    collect its new posts once. Enabling it (for automated polling) stays a separate choice."""
    from app.services.x_discovery import verify_accounts

    acct = db.scalar(select(XAccount).where(XAccount.source_id == s.id))
    if not acct:
        raise Conflict("This X account is no longer monitored.", code="X_ACCOUNT_REMOVED")
    if acct.status != "verified":
        try:
            verify_accounts(db, [acct], actor_id=user.id)
        except AppError:
            db.rollback()
            raise
        db.commit()
        if acct.status != "verified":
            raise Conflict(f"@{acct.username} can't be collected: {acct.verification_error or acct.status}",
                           code="X_ACCOUNT_NOT_VERIFIED")
    job = create_job(db, "x_discovery", entity_type="source", entity_id=s.id, requested_by=user.id)
    emit(db, "x.discover", {"job_id": job.id, "actor_id": user.id, "account_ids": [str(acct.id)],
                            "include_disabled": True})
    db.commit()
    relay_after_commit()
    return JobAccepted(job_id=job.id)


@router.get("/ingest/schedule", summary="Pull schedule monitor",
            description="Whether the scheduler is running, each feed's interval, last and next pull, pulls run vs "
                        "expected and new items over 24 hours, pulls per hour, recent pulls, and X discovery.")
def pull_schedule(db: DB, _: Annotated[User, Depends(require(P.sources_read))],
                  runs: int = Query(default=20, ge=1, le=200)):
    from app.services.ingest_monitor import schedule_overview

    out = schedule_overview(db, runs=runs)
    db.commit()  # x_discovery.status may create its flag row
    return out


@router.get("/source-items", response_model=Page[SourceItemOut])
def list_items(db: DB, _: Annotated[User, Depends(require(P.sources_read))], limit: int | None = None,
               cursor: str | None = None, sport_id: uuid.UUID | None = None, source_id: uuid.UUID | None = None,
               status: str | None = None, since: datetime | None = None,
               q: str | None = Query(default=None, max_length=200)):
    stmt = select(SourceItem)
    if sport_id:
        stmt = stmt.where(SourceItem.sport_id == sport_id)
    if source_id:
        stmt = stmt.where(SourceItem.source_id == source_id)
    if status:
        stmt = stmt.where(SourceItem.status == status)
    if since:
        stmt = stmt.where(SourceItem.fetched_at >= since)
    if q:
        stmt = stmt.where(SourceItem.headline.ilike(f"%{q}%"))
    rows, nxt = paginate(db, stmt, SourceItem, limit, cursor)
    return Page(items=_items_out(db, rows), next_cursor=nxt)


@router.get("/source-items/{item_id}", response_model=SourceItemOut)
def get_item(item_id: uuid.UUID, db: DB, _: Annotated[User, Depends(require(P.sources_read))]):
    return _items_out(db, [get_or_404(db, SourceItem, item_id, "Source item")])[0]


@router.post("/source-items", status_code=201)
def submit_item(body: ManualItemIn, db: DB, user: Annotated[User, Depends(require(P.items_submit))]):
    try:
        item, story = submit_manual_item(db, source_id=body.source_id, url=body.url, headline=body.headline,
                                         note=body.note, item_type=body.item_type, user_id=user.id)
    except AppError:
        db.rollback()
        raise
    db.commit()
    return {"item": SourceItemOut.model_validate(item).model_dump(by_alias=True, mode="json"),
            "story_id": str(story.id)}
