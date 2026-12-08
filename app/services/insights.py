"""Read-only figures for the Usage & Cost, Integration Health and Analytics screens."""

from __future__ import annotations

import calendar
import uuid
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.domain.states import DeliveryState
from app.models import AIRun, Asset, PublishJob, Revision, Template, TemplateVersion, Variant
from app.models.base import utcnow
from app.models.ops import BackgroundJob


def _cost(tokens_in: int, tokens_out: int) -> float:
    """Estimated from token counts at the currently configured prices (so a price change applies to history)."""
    return tokens_in / 1e6 * settings.llm_input_cost_per_mtok + tokens_out / 1e6 * settings.llm_output_cost_per_mtok


def _month_start(d: datetime) -> datetime:
    return d.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def _months_back(start: datetime, n: int) -> datetime:
    y, m = start.year, start.month - n
    while m <= 0:
        m, y = m + 12, y - 1
    return start.replace(year=y, month=m)


# --- Usage & Cost ------------------------------------------------------------------------------

def usage(db: Session, months: int = 6) -> dict[str, Any]:
    now = utcnow()
    this_month = _month_start(now)
    first = _months_back(this_month, months - 1)
    runs = list(db.scalars(select(AIRun).where(AIRun.created_at >= first)))
    renders = list(db.scalars(select(Asset.created_at).where(Asset.kind == "render", Asset.created_at >= first)))

    monthly: dict[str, dict[str, Any]] = {}
    for i in range(months):
        key = _months_back(this_month, months - 1 - i).strftime("%Y-%m")
        monthly[key] = {"month": key, "ai_runs": 0, "ai_failed": 0, "input_tokens": 0, "output_tokens": 0,
                        "ai_cost": 0.0, "renders": 0}
    by_purpose: dict[str, dict[str, Any]] = defaultdict(lambda: {"runs": 0, "failed": 0, "input_tokens": 0,
                                                               "output_tokens": 0, "cost": 0.0})
    by_model: dict[str, dict[str, Any]] = defaultdict(lambda: {"runs": 0, "cost": 0.0})
    days_in_month = calendar.monthrange(now.year, now.month)[1]
    daily = [{"day": d, "cost": 0.0, "runs": 0, "renders": 0} for d in range(1, days_in_month + 1)]

    for r in runs:
        when = r.created_at
        tin, tout = r.input_tokens or 0, r.output_tokens or 0
        cost = _cost(tin, tout)
        m = monthly.get(when.strftime("%Y-%m"))
        if m is not None:
            m["ai_runs"] += 1
            m["ai_failed"] += r.state == "failed"
            m["input_tokens"] += tin
            m["output_tokens"] += tout
            m["ai_cost"] += cost
        if when >= this_month:
            p = by_purpose[r.purpose or "other"]
            p["runs"] += 1
            p["failed"] += r.state == "failed"
            p["input_tokens"] += tin
            p["output_tokens"] += tout
            p["cost"] += cost
            mm = by_model[f"{r.provider}/{r.model}"]
            mm["runs"] += 1
            mm["cost"] += cost
            daily[when.day - 1]["cost"] += cost
            daily[when.day - 1]["runs"] += 1
    for created in renders:
        m = monthly.get(created.strftime("%Y-%m"))
        if m is not None:
            m["renders"] += 1
        if created >= this_month:
            daily[created.day - 1]["renders"] += 1

    cur = monthly[this_month.strftime("%Y-%m")]
    elapsed_days = max(1.0, (now - this_month).total_seconds() / 86400)
    projected = cur["ai_cost"] / elapsed_days * days_in_month

    def budget(used: float, limit: float, projected_use: float) -> dict[str, Any] | None:
        if not limit:
            return None
        return {"limit": limit, "used": used, "used_percent": used / limit * 100,
                "projected": projected_use, "projected_percent": projected_use / limit * 100}

    from app.storage import cloudinary

    media_host = cloudinary.ping() if cloudinary.configured() else {"configured": False}
    posts = list(db.scalars(select(PublishJob.platform).where(PublishJob.state == DeliveryState.published,
                                                             PublishJob.published_at >= this_month)))
    return {
        "generated_at": now.isoformat(),
        "currency": "USD",
        "model": {"provider": settings.llm_provider,
                  "name": settings.openai_model if settings.llm_provider == "openai" else settings.llm_model,
                  "input_cost_per_mtok": settings.llm_input_cost_per_mtok,
                  "output_cost_per_mtok": settings.llm_output_cost_per_mtok},
        "this_month": {**cur, "projected_ai_cost": projected, "days_elapsed": int(elapsed_days),
                       "days_in_month": days_in_month,
                       "posts_published": {p: posts.count(p) for p in sorted(set(posts))}},
        "budgets": {"ai_cost": budget(cur["ai_cost"], settings.llm_monthly_budget_usd, projected),
                    "renders": budget(cur["renders"], settings.render_monthly_budget,
                                      cur["renders"] / elapsed_days * days_in_month)},
        "monthly": list(monthly.values()),
        "daily": daily,
        "by_purpose": [{"purpose": k, **v} for k, v in sorted(by_purpose.items(), key=lambda kv: -kv[1]["cost"])],
        "by_model": [{"model": k, **v} for k, v in sorted(by_model.items(), key=lambda kv: -kv[1]["cost"])],
        "media_host": media_host,
    }


# --- Integration Health ------------------------------------------------------------------------

def error_rates(db: Session, days: int = 7) -> dict[str, Any]:
    since = utcnow() - timedelta(days=days)
    platforms: dict[str, dict[str, int]] = defaultdict(lambda: {"published": 0, "failed": 0, "unknown": 0,
                                                                "pending": 0})
    for platform, state in db.execute(select(PublishJob.platform, PublishJob.state)
                                      .where(PublishJob.updated_at >= since)):
        key = state if state in ("published", "failed", "unknown") else (
            "pending" if state not in ("cancelled",) else None)
        if key:
            platforms[platform][key] += 1
    jobs: dict[str, dict[str, Any]] = defaultdict(lambda: {"succeeded": 0, "failed": 0, "last_error": None,
                                                           "last_failed_at": None})
    for kind, state, err, ended in db.execute(
            select(BackgroundJob.kind, BackgroundJob.state, BackgroundJob.safe_error, BackgroundJob.ended_at)
            .where(BackgroundJob.created_at >= since).order_by(BackgroundJob.created_at)):
        if state == "succeeded":
            jobs[kind]["succeeded"] += 1
        elif state == "failed":
            jobs[kind]["failed"] += 1
            jobs[kind]["last_error"] = (err or "")[:200] or None
            jobs[kind]["last_failed_at"] = ended.isoformat() if ended else None
    ai: dict[str, Any] = {"succeeded": 0, "failed": 0, "last_error": None, "provider": settings.llm_provider}
    for state, err in db.execute(select(AIRun.state, AIRun.safe_error).where(AIRun.created_at >= since)
                                 .order_by(AIRun.created_at)):
        if state == "succeeded":
            ai["succeeded"] += 1
        elif state == "failed":
            ai["failed"] += 1
            ai["last_error"] = err
    from app.storage import cloudinary

    return {"window_days": days,
            "platforms": [{"platform": p, **v} for p, v in sorted(platforms.items())],
            "jobs": [{"kind": k, **v} for k, v in sorted(jobs.items())],
            "ai": ai,
            "media_host": {"cloudinary_configured": cloudinary.configured()}}


# --- Analytics -------------------------------------------------------------------------------

def post_details(db: Session, job_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Headline and card template for each published job (for grouping by template)."""
    out: dict[str, dict[str, Any]] = {}
    tv_names: dict[str, str] = {}
    for jid in job_ids:
        job = db.get(PublishJob, uuid.UUID(jid))
        rev = db.get(Revision, job.revision_id) if job else None
        variant = db.get(Variant, job.variant_id) if job else None
        template = None
        for aid in (variant.media_asset_ids if variant else None) or []:
            asset = db.get(Asset, uuid.UUID(str(aid)))
            tvid = (asset.provenance or {}).get("template_version_id") if asset else None
            if tvid:
                if tvid not in tv_names:
                    tv = db.get(TemplateVersion, uuid.UUID(tvid))
                    t = db.get(Template, tv.template_id) if tv else None
                    tv_names[tvid] = t.name if t else "Unknown template"
                template = tv_names[tvid]
                break
        out[jid] = {"headline": rev.headline if rev else None,
                    "template": template or ("Text only" if variant and not variant.media_asset_ids else "Image")}
    return out
