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
    from app.services.editorial import generate_revision

    return generate_revision(db, _uuid(p["draft_id"]), _uuid(p["job_id"]) if p.get("job_id") else None)


@handler("revision.render", queue="render")
def revision_render(db: Session, p: dict):
    from app.services.rendering import run_render

    return run_render(db, p)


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
    from app.services.ingestion import sources_due

    n = 0
    for s in sources_due(db):
        job = create_job(db, "source_sync", entity_type="source", entity_id=s.id)
        emit(db, "source.sync", {"job_id": job.id, "source_id": s.id})
        n += 1
    return {"scheduled": n}


@handler("periodic.refresh_tokens", queue="publish")
def refresh_tokens(db: Session, p: dict):
    from app.services.accounts import refresh_expiring_tokens

    return refresh_expiring_tokens(db)


@handler("periodic.expire_leases", queue="publish")
def expire_leases(db: Session, p: dict):
    from app.services.publishing import expire_leases as _expire

    return {"marked_unknown": _expire(db)}


@handler("periodic.collect_metrics", queue="analytics")
def collect_metrics(db: Session, p: dict):
    from app.services.analytics import collect_metrics as _collect

    return {"snapshots": _collect(db)}


@handler("periodic.retention", queue="normalize")
def retention(db: Session, p: dict):
    from app.services.retention import purge_expired

    return purge_expired(db)
