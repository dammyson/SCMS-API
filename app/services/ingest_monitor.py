"""The pull schedule at a glance: is the scheduler alive, is each feed pulled on time, what came in.

A pull that never started (scheduler down, worker refused by the database) leaves no ingest run, so
"missed" pulls are counted from what each feed's interval says should have happened.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.flags import get_flag, set_flag
from app.domain.states import SourceKind
from app.models import IngestRun, Source, SourceItem
from app.models.base import utcnow

HEARTBEAT = "scheduler_heartbeat"
TICK_SECONDS = 60  # periodic.schedule_sources runs every minute (celery_app beat_schedule)
GRACE = timedelta(minutes=3)  # a pull this late past its due time counts as overdue


def beat(db: Session) -> None:
    """Called by the per-minute source check: proof the scheduler and worker are running."""
    set_flag(db, HEARTBEAT, {"at": utcnow().isoformat()})


def _aware(dt: datetime | None) -> datetime | None:
    return dt if dt is None or dt.tzinfo else dt.replace(tzinfo=UTC)


def schedule_overview(db: Session, *, runs: int = 20) -> dict[str, Any]:
    now = utcnow()
    day = now - timedelta(hours=24)
    hb = get_flag(db, HEARTBEAT).get("at")
    last_tick = datetime.fromisoformat(hb) if hb else None

    feeds = list(db.scalars(select(Source).where(Source.kind.notin_([SourceKind.manual, SourceKind.x]))
                            .order_by(Source.name)))
    ids = [s.id for s in feeds]
    by_state: dict[tuple, int] = {}
    for sid, state, n in db.execute(select(IngestRun.source_id, IngestRun.state, func.count(IngestRun.id))
                                    .where(IngestRun.created_at >= day).group_by(IngestRun.source_id,
                                                                                 IngestRun.state)):
        by_state[(sid, state)] = n
    new_items = dict(db.execute(select(SourceItem.source_id, func.count(SourceItem.id))
                                .where(SourceItem.fetched_at >= day).group_by(SourceItem.source_id)).all())
    latest: dict = {}
    for r in db.scalars(select(IngestRun).where(IngestRun.source_id.in_(ids))
                        .order_by(IngestRun.created_at.desc()).limit(500)):
        latest.setdefault(r.source_id, r)

    out_sources, totals = [], {"expected_24h": 0, "ran_24h": 0, "succeeded_24h": 0, "failed_24h": 0,
                               "new_items_24h": 0}
    next_pull = None
    for s in feeds:
        poll = timedelta(seconds=max(60, s.poll_seconds))
        since = max(day, _aware(s.created_at))
        expected = int((now - since) / poll) if s.enabled else 0
        ok = by_state.get((s.id, "succeeded"), 0) + by_state.get((s.id, "partial"), 0)
        failed = by_state.get((s.id, "failed"), 0)
        last = _aware(s.last_synced_at)
        due = (last + poll) if last else now
        run = latest.get(s.id)
        if not s.enabled:
            status = "off"
        elif (run and run.state == "failed") or s.last_error:
            status = "failing"
        elif last is None:
            status = "waiting"
        elif now > due + GRACE:
            status = "overdue"
        else:
            status = "on_time"
        row = {
            "id": s.id, "name": s.name, "kind": s.kind, "enabled": s.enabled,
            "poll_minutes": round(s.poll_seconds / 60, 1), "last_synced_at": last,
            "next_due_at": due if s.enabled else None,
            "overdue_minutes": max(0, int((now - due).total_seconds() // 60)) if s.enabled and status == "overdue"
            else 0,
            "status": status, "last_error": s.last_error,
            "expected_24h": expected, "ran_24h": ok + failed, "succeeded_24h": ok, "failed_24h": failed,
            "missed_24h": max(0, expected - ok - failed), "new_items_24h": new_items.get(s.id, 0),
            "last_run": {"state": run.state, "started_at": run.started_at, "ended_at": run.ended_at,
                         "items_new": run.items_new, "items_duplicate": run.items_duplicate,
                         "error": run.safe_error} if run else None,
        }
        out_sources.append(row)
        if s.enabled:
            for k in ("expected_24h", "ran_24h", "succeeded_24h", "failed_24h", "new_items_24h"):
                totals[k] += row[k]
            if next_pull is None or due < next_pull["at"]:
                next_pull = {"source_id": s.id, "name": s.name, "at": due}
    totals["missed_24h"] = max(0, totals["expected_24h"] - totals["ran_24h"])
    totals["on_schedule_percent"] = (round(min(100.0, 100 * totals["ran_24h"] / totals["expected_24h"]), 1)
                                     if totals["expected_24h"] else None)

    # pulls per hour for the last 24 hours, against what the intervals call for
    start = now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=23)
    hourly = {(start + timedelta(hours=i)): {"ran": 0, "failed": 0} for i in range(24)}
    for created, state in db.execute(select(IngestRun.created_at, IngestRun.state)
                                     .where(IngestRun.created_at >= start, IngestRun.source_id.in_(ids))):
        h = _aware(created).replace(minute=0, second=0, microsecond=0)
        if h in hourly:
            hourly[h]["ran"] += 1
            hourly[h]["failed"] += state == "failed"
    per_hour = sum(3600 / max(60, s.poll_seconds) for s in feeds if s.enabled)

    names = {s.id: s.name for s in db.scalars(select(Source))}
    recent = [{"id": r.id, "source_id": r.source_id, "source_name": names.get(r.source_id, "Removed source"),
               "state": r.state, "started_at": r.started_at, "ended_at": r.ended_at,
               # started_at is stamped when the row is written, which can be a moment after it ends
               "duration_ms": max(0, int((r.ended_at - r.started_at).total_seconds() * 1000))
               if r.ended_at and r.started_at else None,
               "items_new": r.items_new, "items_duplicate": r.items_duplicate, "error": r.safe_error}
              for r in db.scalars(select(IngestRun).order_by(IngestRun.created_at.desc()).limit(runs))]

    from app.services import x_discovery as xd

    xs = xd.status(db)
    m = xs["monitoring"]
    return {
        "checked_at": now,
        "scheduler": {"last_tick_at": last_tick, "tick_seconds": TICK_SECONDS,
                      "running": bool(last_tick and now - last_tick < timedelta(seconds=3 * TICK_SECONDS))},
        "totals": totals,
        "next_pull": next_pull,
        "sources": out_sources,
        "hourly": [{"hour": h, "ran": v["ran"], "failed": v["failed"], "expected": round(per_hour, 1)}
                   for h, v in hourly.items()],
        "recent_runs": recent,
        "x": {"monitoring_enabled": m["enabled"], "interval_minutes": m["interval_minutes"],
              "last_run_at": m["last_scheduled_run_at"], "next_run_at": m["next_run_at"],
              "paused_until": m["paused_until"], "pause_reason": m["pause_reason"],
              "token_configured": xs["token_configured"], "accounts": xs["accounts"],
              "spent_today_usd": xs["budget"]["spent_today_usd"], "daily_budget_usd": xs["budget"]["daily_usd"],
              "posts_today": xs["posts"]["today"]},
    }
