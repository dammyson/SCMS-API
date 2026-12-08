"""Topic registry, transactional outbox and background job tracking.

State changes and the events that trigger work commit atomically (``emit`` writes an outbox row
in the caller's transaction). ``relay`` later hands committed events to Celery, or runs them
inline when ``TASKS_EAGER`` is set (tests / single-process dev).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.core.logging import get_logger, new_trace_id, trace_id_var
from app.db import SessionLocal
from app.domain.states import JobState
from app.models import BackgroundJob, OutboxEvent
from app.models.base import utcnow

log = get_logger(__name__)

Handler = Callable[[Session, dict[str, Any]], dict[str, Any] | None]


class _Topic:
    def __init__(self, fn: Handler, queue: str):
        self.fn, self.queue = fn, queue


HANDLERS: dict[str, _Topic] = {}


def handler(topic: str, queue: str):
    def deco(fn: Handler) -> Handler:
        HANDLERS[topic] = _Topic(fn, queue)
        return fn

    return deco


def create_job(db: Session, kind: str, *, entity_type: str | None = None, entity_id: uuid.UUID | None = None,
               requested_by: uuid.UUID | None = None) -> BackgroundJob:
    job = BackgroundJob(id=uuid.uuid4(), kind=kind, entity_type=entity_type, entity_id=entity_id,
                        requested_by=requested_by, trace_id=trace_id_var.get() or new_trace_id())
    db.add(job)
    return job


def emit(db: Session, topic: str, payload: dict[str, Any], delay_seconds: float = 0) -> OutboxEvent:
    if topic not in HANDLERS:
        _ensure_handlers_loaded()
    if topic not in HANDLERS:
        raise KeyError(f"unknown topic {topic}")
    ev = OutboxEvent(topic=topic, payload={k: (str(v) if isinstance(v, uuid.UUID) else v)
                                           for k, v in payload.items()},
                     available_at=utcnow() + timedelta(seconds=delay_seconds))
    db.add(ev)
    return ev


def _ensure_handlers_loaded() -> None:
    import app.workers.handlers  # noqa: F401  (registers topics)


def execute(topic: str, payload: dict[str, Any]) -> None:
    """Run one topic handler in its own transaction and maintain its BackgroundJob record."""
    _ensure_handlers_loaded()
    t = HANDLERS[topic]
    job_id = payload.get("job_id")
    token = trace_id_var.set(payload.get("trace_id") or new_trace_id())
    try:
        if job_id:
            with SessionLocal() as db:
                job = db.get(BackgroundJob, uuid.UUID(job_id))
                if job and job.state in (JobState.succeeded, JobState.failed):
                    return  # at-least-once delivery: already done
                if job:
                    job.state, job.started_at = JobState.running, utcnow()
                    db.commit()
        db = SessionLocal()
        try:
            result = t.fn(db, payload) or {}
            db.commit()
        except Exception as e:  # noqa: BLE001
            db.rollback()
            log.exception("task_failed", extra={"topic": topic, "job_id": job_id})
            if job_id:
                _finish_job(uuid.UUID(job_id), JobState.failed, error=_safe_error(e))
            if not job_id or not settings.tasks_eager:
                raise
            return
        finally:
            db.close()
        if job_id:
            _finish_job(uuid.UUID(job_id), JobState.succeeded, result=result)
        if not settings.tasks_eager:
            # hand follow-up events to the broker now; beat's periodic relay is only the safety net
            relay_after_commit()
    finally:
        trace_id_var.reset(token)


def _safe_error(e: Exception) -> str:
    from app.core.errors import AppError

    if isinstance(e, AppError):
        return f"{e.code}: {e.message}"
    return f"{type(e).__name__}: task failed (see logs with trace id)"


def _finish_job(job_id: uuid.UUID, state: str, result: dict | None = None, error: str | None = None) -> None:
    with SessionLocal() as db:
        job = db.get(BackgroundJob, job_id)
        if not job:
            return
        job.state, job.ended_at = state, utcnow()
        if result is not None:
            job.result = {k: (str(v) if isinstance(v, uuid.UUID) else v) for k, v in result.items()}
        job.safe_error = error
        db.commit()


def relay(limit: int = 200, max_rounds: int = 20) -> int:
    """Dispatch committed outbox events. Safe to run concurrently (row locks, SKIP LOCKED)."""
    _ensure_handlers_loaded()
    sent = 0
    for _ in range(max_rounds):
        with SessionLocal() as db:
            events = list(db.scalars(
                select(OutboxEvent)
                .where(OutboxEvent.sent_at.is_(None), OutboxEvent.available_at <= utcnow())
                .order_by(OutboxEvent.created_at)
                .limit(limit)
                .with_for_update(skip_locked=True)
            ))
            if not events:
                return sent
            batch = [(e.topic, dict(e.payload)) for e in events]
            if not settings.tasks_eager:
                from app.workers.celery_app import celery_app

                for ev, (topic, payload) in zip(events, batch, strict=True):
                    try:
                        celery_app.send_task("app.workers.tasks.run_topic", args=[topic, payload],
                                             queue=HANDLERS[topic].queue)
                        ev.sent_at = utcnow()
                    except Exception as e:  # noqa: BLE001  broker down: retry on next relay
                        ev.retries += 1
                        ev.last_error = type(e).__name__
            else:
                for ev in events:
                    ev.sent_at = utcnow()
            db.commit()
        sent += len(batch)
        if settings.tasks_eager:
            for topic, payload in batch:
                execute(topic, payload)
        else:
            return sent
    return sent


def relay_after_commit() -> None:
    """Called by API handlers after commit. In eager mode work runs now; otherwise beat relays."""
    try:
        relay()
    except Exception:  # noqa: BLE001 - events stay in the outbox and are retried by beat
        log.warning("outbox_relay_deferred", exc_info=True)
        if settings.tasks_eager:
            raise
