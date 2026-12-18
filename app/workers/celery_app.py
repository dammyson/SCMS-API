"""Celery application. Queues: ingest, normalize, research, verify, generate, render, publish, analytics.

Run exactly ONE beat instance (``celery -A app.workers.celery_app beat``); every periodic task
also takes a short Redis lock so an accidental second scheduler cannot double-run work.
"""

from __future__ import annotations

from celery import Celery
from kombu import Queue

from app.config import settings
from app.core.logging import configure_logging

configure_logging(settings.log_level, settings.log_json)

QUEUES = ["ingest", "normalize", "research", "verify", "generate", "render", "publish", "analytics", "default"]

celery_app = Celery("aisocial", broker=settings.broker_url, include=["app.workers.tasks"])
celery_app.conf.update(
    task_queues=[Queue(q) for q in QUEUES],
    task_default_queue="default",
    task_acks_late=True,  # at-least-once; handlers are idempotent
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_time_limit=900,
    task_soft_time_limit=840,
    broker_connection_retry_on_startup=True,
    timezone="UTC",
    enable_utc=True,
    beat_schedule={
        "relay-outbox": {"task": "app.workers.tasks.relay_outbox", "schedule": 5.0, "options": {"queue": "default"}},
        "dispatch-publish": {"task": "app.workers.tasks.periodic", "schedule": 15.0,
                             "args": ["publish.dispatch"], "options": {"queue": "publish"}},
        "schedule-sources": {"task": "app.workers.tasks.periodic", "schedule": 60.0,
                             "args": ["periodic.schedule_sources"], "options": {"queue": "ingest"}},
        # does nothing until X discovery's automated monitoring is switched on; the interval is its own
        "x-discovery": {"task": "app.workers.tasks.periodic", "schedule": 60.0,
                        "args": ["periodic.x_discovery"], "options": {"queue": "ingest"}},
        "refresh-tokens": {"task": "app.workers.tasks.periodic", "schedule": 300.0,
                           "args": ["periodic.refresh_tokens"], "options": {"queue": "publish"}},
        "expire-leases": {"task": "app.workers.tasks.periodic", "schedule": 60.0,
                          "args": ["periodic.expire_leases"], "options": {"queue": "publish"}},
        "collect-metrics": {"task": "app.workers.tasks.periodic", "schedule": 1800.0,
                            "args": ["periodic.collect_metrics"], "options": {"queue": "analytics"}},
        "retention": {"task": "app.workers.tasks.periodic", "schedule": 3600.0,
                      "args": ["periodic.retention"], "options": {"queue": "normalize"}},
    },
)
