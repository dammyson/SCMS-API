"""Source sync orchestration. The cursor advances only in the same transaction as the items."""

from __future__ import annotations

import uuid
from datetime import timedelta

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core.audit import audit
from app.core.errors import AppError, BadRequest, Conflict, NotFound
from app.core.logging import trace_id_var
from app.core.netguard import FetchBlocked, check_url
from app.domain.states import SourceKind
from app.ingest.adapters import AdapterError, RawItem, get_adapter
from app.ingest.normalize import normalize
from app.models import Claim, IngestRun, Source, SourceItem, Story
from app.models.base import utcnow
from app.services.clustering import cluster_item
from app.workers.registry import emit


def ingest_raw(db: Session, source: Source, raw: RawItem, submitted_by: uuid.UUID | None = None
               ) -> tuple[SourceItem | None, Story | None]:
    if not raw.headline:
        return None, None
    n = normalize(db, source, raw)
    conds = [SourceItem.content_hash == n.content_hash]
    if n.external_id:
        conds.append(SourceItem.external_id == n.external_id)
    if db.scalar(select(SourceItem.id).where(SourceItem.source_id == source.id, or_(*conds))):
        return None, None  # exact duplicate (provider id or hash)
    item = SourceItem(
        source_id=source.id, external_id=n.external_id, canonical_url=n.canonical_url, content_hash=n.content_hash,
        family_key=n.family_key, headline=n.headline, excerpt=n.excerpt, item_type=raw.item_type,
        language=raw.language, sport_id=source.sport_id, league_id=n.league_id, event_key=raw.event_key,
        entities=n.entities, meta=n.meta, rights=n.rights, source_published_at=raw.published_at,
        retention_until=n.retention_until, submitted_by=submitted_by)
    db.add(item)
    db.flush()
    story = cluster_item(db, item)
    return item, story


def sync_source(db: Session, source_id: uuid.UUID, job_id: uuid.UUID | None = None) -> dict:
    source = db.get(Source, source_id)
    if not source:
        raise NotFound("Source not found.")
    if not source.enabled:
        return {"skipped": "source disabled"}
    run = IngestRun(source_id=source.id, job_id=job_id, trace_id=trace_id_var.get(), items_new=0,
                    items_duplicate=0, state="running")
    adapter = get_adapter(db, source)
    try:
        result = adapter.fetch(source.cursor, None)
    except AdapterError as e:
        db.rollback()
        run = IngestRun(source_id=source_id, job_id=job_id, trace_id=trace_id_var.get(), state="failed",
                        ended_at=utcnow(), safe_error=str(e)[:300])
        db.add(run)
        src = db.get(Source, source_id)
        src.last_error = str(e)[:300]
        db.commit()
        raise AppError(f"Source fetch failed: {e}", code="SOURCE_FETCH_FAILED") from e
    db.add(run)
    touched: dict[uuid.UUID, Story] = {}
    for raw in result.items:
        item, story = ingest_raw(db, source, raw)
        if item is None:
            run.items_duplicate += 1
            continue
        run.items_new += 1
        touched[story.id] = story
    source.cursor = result.next_cursor
    source.last_synced_at, source.last_error = utcnow(), None
    run.state, run.ended_at = "succeeded", utcnow()
    # Structured/authoritative sources verify immediately so routine results draft fast; stories
    # that already carry claims are re-verified because new evidence can confirm or contradict them.
    for sid in touched:
        if source.tier <= 2 or db.scalar(select(Claim.id).where(Claim.story_id == sid).limit(1)):
            emit(db, "story.verify", {"story_id": sid})
    return {"items_new": run.items_new, "items_duplicate": run.items_duplicate, "stories": [str(s) for s in touched],
            "next_cursor": source.cursor}


def submit_manual_item(db: Session, *, source_id: uuid.UUID, url: str, headline: str, note: str | None,
                       item_type: str, user_id: uuid.UUID) -> tuple[SourceItem, Story]:
    source = db.get(Source, source_id)
    if not source:
        raise NotFound("Source not found.")
    if source.kind != SourceKind.manual:
        raise Conflict("Links can only be submitted to manual sources.", code="SOURCE_NOT_MANUAL")
    try:
        check_url(url, source.allowed_hosts or [])
    except FetchBlocked as e:
        raise BadRequest(f"Link rejected: {e}", code="LINK_NOT_ALLOWED") from e
    except Exception:  # noqa: BLE001 - DNS failure etc: still a well-formed allowlisted link
        pass
    # The page itself is not fetched or copied: editors supply the headline/metadata.
    item, story = ingest_raw(db, source, RawItem(headline=headline, url=url, excerpt=note, item_type=item_type,
                                                 external_id=None, published_at=utcnow()), submitted_by=user_id)
    if item is None:
        raise Conflict("This link was already submitted.", code="DUPLICATE_ITEM")
    audit(db, actor_id=user_id, action="source_item.submitted", entity_type="source_item", entity_id=item.id,
          summary={"source_id": str(source.id), "url": item.canonical_url})
    return item, story


def sources_due(db: Session) -> list[Source]:
    now = utcnow()
    out = []
    for s in db.scalars(select(Source).where(Source.enabled.is_(True),
                                             Source.kind.notin_([SourceKind.manual, SourceKind.x]))):
        if s.last_synced_at is None or s.last_synced_at + timedelta(seconds=s.poll_seconds) <= now:
            out.append(s)
    return out
