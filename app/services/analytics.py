from __future__ import annotations

import uuid
from collections import defaultdict
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.secrets import get_secret
from app.domain.states import AccountStatus, DeliveryState
from app.models import MetricsSnapshot, PublishJob, SocialAccount
from app.models.base import utcnow
from app.providers.base import AccountCreds, ProviderError
from app.providers.registry import get_provider


def collect_metrics(db: Session, max_age_days: int = 7) -> int:
    """Snapshot provider metrics for recent published posts. Missing values are stored as unavailable."""
    since = utcnow() - timedelta(days=max_age_days)
    measured_at = utcnow().replace(second=0, microsecond=0)
    n = 0
    for job in db.scalars(select(PublishJob).where(PublishJob.state == DeliveryState.published,
                                                   PublishJob.published_at >= since)):
        acct = db.get(SocialAccount, job.account_id)
        if acct.status != AccountStatus.active:
            continue
        try:
            metrics = get_provider(db, acct.platform).fetch_metrics(
                AccountCreds(acct.external_account_id, get_secret(db, acct.token_secret_ref)), job.remote_post_id)
        except ProviderError:
            metrics = {}
        for name, value in metrics.items():
            if db.scalar(select(MetricsSnapshot.id).where(MetricsSnapshot.job_id == job.id,
                                                          MetricsSnapshot.measured_at == measured_at,
                                                          MetricsSnapshot.metric_name == name)):
                continue
            db.add(MetricsSnapshot(job_id=job.id, measured_at=measured_at, metric_name=name,
                                   value=None if value is None else float(value), source=acct.platform,
                                   availability="available" if value is not None else "unavailable"))
            n += 1
    return n


def summary(db: Session, start: datetime, end: datetime, account_id: uuid.UUID | None) -> dict:
    q = select(PublishJob).where(PublishJob.published_at >= start, PublishJob.published_at < end,
                                 PublishJob.state == DeliveryState.published)
    if account_id:
        q = q.where(PublishJob.account_id == account_id)
    jobs = list(db.scalars(q))
    posts, totals = [], defaultdict(float)
    unavailable: set[str] = set()
    freshest = None
    for job in jobs:
        latest_at = db.scalar(select(func.max(MetricsSnapshot.measured_at)).where(MetricsSnapshot.job_id == job.id))
        metrics = {}
        if latest_at:
            freshest = max(freshest, latest_at) if freshest else latest_at
            for m in db.scalars(select(MetricsSnapshot).where(MetricsSnapshot.job_id == job.id,
                                                              MetricsSnapshot.measured_at == latest_at)):
                metrics[m.metric_name] = m.value
                if m.value is None:
                    unavailable.add(m.metric_name)
                else:
                    totals[m.metric_name] += m.value
        posts.append({"job_id": str(job.id), "platform": job.platform, "account_id": str(job.account_id),
                      "remote_url": job.remote_url, "published_at": job.published_at.isoformat(),
                      "metrics": metrics, "measured_at": latest_at.isoformat() if latest_at else None})
    return {"range": {"from": start.isoformat(), "to": end.isoformat()}, "posts": posts, "totals": dict(totals),
            "unavailable_metrics": sorted(unavailable),
            "freshness": {"latest_measured_at": freshest.isoformat() if freshest else None}}
