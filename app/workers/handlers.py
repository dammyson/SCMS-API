"""Topic handlers. Each runs in its own DB transaction (see registry.execute)."""

from __future__ import annotations

import uuid

from sqlalchemy.orm import Session

from app.core.redis import short_lock
from app.workers.registry import create_job, emit, handler


def _uuid(v) -> uuid.UUID:
    return v if isinstance(v, uuid.UUID) else uuid.UUID(str(v))


@handler("source.sync", queue="ingest")
def source_sync(db: Session, p: dict):
    from app.services.ingestion import sync_source

    with short_lock(f"source-sync:{p['source_id']}", 300) as got:
        if not got:
            return {"skipped": "sync already running"}
        return sync_source(db, _uuid(p["source_id"]), _uuid(p["job_id"]) if p.get("job_id") else None)


@handler("story.verify", queue="verify")
def story_verify(db: Session, p: dict):
    from app.services.verification import run_verification

    res = run_verification(db, _uuid(p["story_id"]), _uuid(p["job_id"]) if p.get("job_id") else None,
                           _uuid(p["actor_id"]) if p.get("actor_id") else None)
    if res.get("story_state") == "verified":
        emit(db, "automation.evaluate", {"story_id": p["story_id"]})
    return res


@handler("automation.evaluate", queue="research")
def automation_evaluate(db: Session, p: dict):
    from app.services.automation import apply_rules_to_story

    return {"drafts": [str(d) for d in apply_rules_to_story(db, _uuid(p["story_id"]))]}


@handler("draft.generate", queue="generate")
def draft_generate(db: Session, p: dict):
    from app.models import Draft
    from app.services.editorial import generate_revision

    res = generate_revision(db, _uuid(p["draft_id"]), _uuid(p["job_id"]) if p.get("job_id") else None)
    draft = db.get(Draft, _uuid(p["draft_id"]))
    # automated drafts move on now, or after their card render (Instagram needs the image)
    if draft and draft.automation_rule_id and not res.get("render_job_id"):
        emit(db, "automation.advance", {"draft_id": draft.id})
    return res


@handler("revision.render", queue="render")
def revision_render(db: Session, p: dict):
    from app.models import Draft, Revision
    from app.services.rendering import run_render

    res = run_render(db, p)
    rev = db.get(Revision, _uuid(p["revision_id"]))
    draft = db.get(Draft, rev.draft_id) if rev else None
    if draft and draft.automation_rule_id and rev.author_id is None and res.get("attached_to_revision"):
        emit(db, "automation.advance", {"draft_id": draft.id})
    return res


@handler("revision.automated_card", queue="render")
def revision_automated_card(db: Session, p: dict):
    from app.models import Revision
    from app.render.studio import CardError
    from app.services.automation import hold_draft
    from app.services.rendering import draw_automated_card

    rev = db.get(Revision, _uuid(p["revision_id"]))
    if not rev:
        return {"skipped": "revision vanished"}
    try:
        res = draw_automated_card(db, rev.id)
    except CardError as e:
        # no plain stand-in card: a person finishes it in Studio
        return hold_draft(db, rev.draft_id, f"card not drawn: {e}")
    if res.get("attached_to_revision"):
        emit(db, "automation.advance", {"draft_id": rev.draft_id})
    return res


@handler("automation.advance", queue="research")
def automation_advance(db: Session, p: dict):
    from app.services.automation import advance

    with short_lock(f"automation-advance:{p['draft_id']}", 120) as got:
        if not got:
            return {"skipped": "already advancing"}
        return advance(db, _uuid(p["draft_id"]))


@handler("publish.dispatch", queue="publish")
def publish_dispatch(db: Session, p: dict):
    from app.services.publishing import dispatch_due

    return {"queued": dispatch_due(db)}


@handler("publish.send", queue="publish")
def publish_send(db: Session, p: dict):
    from app.services.publishing import send_job

    db.close()  # send_job manages its own short transactions around the external call
    return send_job(_uuid(p["job_id"]))


# --- periodic --------------------------------------------------------------------------

@handler("periodic.schedule_sources", queue="ingest")
def schedule_sources(db: Session, p: dict):
    from app.services.ingest_monitor import beat
    from app.services.ingestion import sources_due

    beat(db)

    n = 0
    for s in sources_due(db):
        job = create_job(db, "source_sync", entity_type="source", entity_id=s.id)
        emit(db, "source.sync", {"job_id": job.id, "source_id": s.id})
        n += 1
    return {"scheduled": n}


@handler("periodic.x_discovery", queue="ingest")
def x_discovery_tick(db: Session, p: dict):
    from app.services.x_discovery import periodic_tick

    with short_lock("x-discovery", 600) as got:
        return periodic_tick(db) if got else {"skipped": "discovery already running"}


@handler("x.discover", queue="ingest")
def x_discover(db: Session, p: dict):
    from app.services.x_discovery import discover

    with short_lock("x-discovery", 600) as got:
        if not got:
            return {"skipped": "discovery already running"}
        return discover(db, trigger="manual", account_ids=[_uuid(a) for a in p.get("account_ids") or []] or None,
                        actor_id=_uuid(p["actor_id"]) if p.get("actor_id") else None,
                        include_disabled=bool(p.get("include_disabled")),
                        job_id=_uuid(p["job_id"]) if p.get("job_id") else None)


@handler("periodic.refresh_tokens", queue="publish")
def refresh_tokens(db: Session, p: dict):
    from app.services.accounts import refresh_expiring_tokens

    return refresh_expiring_tokens(db)


@handler("periodic.expire_leases", queue="publish")
def expire_leases(db: Session, p: dict):
    from app.services.publishing import expire_leases as _expire
    from app.services.publishing import recover_unsent

    return {"marked_unknown": _expire(db), **recover_unsent(db)}


@handler("periodic.collect_metrics", queue="analytics")
def collect_metrics(db: Session, p: dict):
    from app.services.analytics import collect_metrics as _collect

    return {"snapshots": _collect(db)}


@handler("periodic.retention", queue="normalize")
def retention(db: Session, p: dict):
    from app.services.retention import purge_expired

    return purge_expired(db)
