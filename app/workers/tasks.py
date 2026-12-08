from __future__ import annotations

from app.core.redis import short_lock
from app.workers import handlers  # noqa: F401  (register topics)
from app.workers.celery_app import celery_app
from app.workers.registry import execute, relay


@celery_app.task(name="app.workers.tasks.run_topic")
def run_topic(topic: str, payload: dict) -> None:
    execute(topic, payload)


@celery_app.task(name="app.workers.tasks.relay_outbox")
def relay_outbox() -> int:
    with short_lock("beat:relay-outbox", 30) as got:
        return relay() if got else 0


@celery_app.task(name="app.workers.tasks.periodic")
def periodic(topic: str) -> None:
    with short_lock(f"beat:{topic}", 55) as got:
        if got:
            execute(topic, {})
            relay()
