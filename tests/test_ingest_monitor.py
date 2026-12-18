"""Pull schedule monitor: scheduler heartbeat, per-feed timing, missed pulls and recent runs."""

from __future__ import annotations

import uuid
from datetime import timedelta

from app.db import SessionLocal
from app.models import Source
from app.models.base import utcnow
from app.workers.registry import execute, relay
from tests.helpers import create_source


def test_overview_reports_scheduler_feeds_and_runs(admin, editor):
    src = create_source(admin, poll_seconds=600)
    sched = editor.get("/ingest/schedule")
    assert sched.status_code == 200, sched.text
    body = sched.json()
    assert body["scheduler"]["running"] is False and body["scheduler"]["last_tick_at"] is None
    (feed,) = body["sources"]
    assert feed["status"] == "waiting" and feed["poll_minutes"] == 10 and feed["last_run"] is None

    execute("periodic.schedule_sources", {})  # the per-minute check (also pulls the due feed)
    relay()
    body = admin.get("/ingest/schedule").json()
    assert body["scheduler"]["running"] is True
    (feed,) = body["sources"]
    assert feed["status"] == "on_time" and feed["ran_24h"] == 1 and feed["new_items_24h"] > 0
    assert feed["last_run"]["state"] == "succeeded"
    assert body["recent_runs"][0]["source_name"] == "Licensed results"
    assert body["next_pull"]["name"] == "Licensed results"
    assert len(body["hourly"]) == 24 and sum(h["ran"] for h in body["hourly"]) == 1
    assert body["x"]["monitoring_enabled"] is False

    # a feed that should have been pulled 5 times in the last hour but wasn't
    with SessionLocal() as db:
        s = db.get(Source, uuid.UUID(src["id"]))
        s.created_at = utcnow() - timedelta(hours=1)
        s.last_synced_at = utcnow() - timedelta(minutes=50)
        db.commit()
    (feed,) = admin.get("/ingest/schedule").json()["sources"]
    assert feed["status"] == "overdue" and feed["overdue_minutes"] >= 39
    assert feed["expected_24h"] == 6 and feed["missed_24h"] == 5


def test_failing_and_disabled_feeds(admin):
    bad = create_source(admin, name="Broken feed", endpoint="fixture://missing.json")
    r = admin.post(f"/sources/{bad['id']}/sync")
    assert r.status_code == 202
    off = create_source(admin, name="Paused feed", enabled=False)
    rows = {f["name"]: f for f in admin.get("/ingest/schedule").json()["sources"]}
    assert rows["Broken feed"]["status"] == "failing" and rows["Broken feed"]["failed_24h"] == 1
    assert "fixture not found" in rows["Broken feed"]["last_error"]
    assert rows["Paused feed"]["status"] == "off" and rows["Paused feed"]["next_due_at"] is None
    assert off["id"] == rows["Paused feed"]["id"]
