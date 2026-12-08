from __future__ import annotations

from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select

from app.api.deps import DB, CurrentUser, require
from app.config import settings
from app.core.flags import PUBLISHING_PAUSED, get_flag
from app.core.rbac import P
from app.domain.states import DeliveryState, RevisionState
from app.models import OutboxEvent, PublishJob, Revision, SocialAccount, SourceItem, Story, User
from app.models.base import utcnow
from app.providers.registry import live_platforms
from app.schemas import MeOut, UserOut

router = APIRouter(tags=["identity"])


@router.get("/me", response_model=MeOut)
def me(user: CurrentUser):
    base = UserOut.model_validate(user).model_dump()
    return MeOut(**base, permissions=sorted(user.permissions), env=settings.env, publish_mode=settings.publish_mode)


@router.get("/dashboard")
def dashboard(db: DB, _: Annotated[User, Depends(require(P.dashboard_read))],
              hours: int = Query(default=24, ge=1, le=24 * 30)):
    since = utcnow() - timedelta(hours=hours)
    stories = dict(db.execute(select(Story.state, func.count()).group_by(Story.state)).all())
    jobs = dict(db.execute(select(PublishJob.state, func.count()).where(PublishJob.updated_at >= since)
                           .group_by(PublishJob.state)).all())
    accounts = [{"id": str(a.id), "platform": a.platform, "display_name": a.display_name, "status": a.status,
                 "expires_at": a.expires_at.isoformat() if a.expires_at else None, "last_error": a.last_error}
                for a in db.scalars(select(SocialAccount).where(SocialAccount.env == settings.env))]
    oldest_outbox = db.scalar(select(func.min(OutboxEvent.created_at)).where(OutboxEvent.sent_at.is_(None)))
    return {
        "time_range": {"from": since.isoformat(), "to": utcnow().isoformat(), "hours": hours},
        "items_ingested": db.scalar(select(func.count()).select_from(SourceItem).where(SourceItem.fetched_at >= since)),
        "stories_by_state": stories,
        "pending_approvals": db.scalar(select(func.count()).select_from(Revision)
                                       .where(Revision.state == RevisionState.in_review)),
        "deliveries_by_state": jobs,
        "unknown_deliveries": db.scalar(select(func.count()).select_from(PublishJob)
                                        .where(PublishJob.state == DeliveryState.unknown)),
        "channel_health": accounts,
        "publishing": {"mode": settings.publish_mode, "live_platforms": live_platforms(),
                       **get_flag(db, PUBLISHING_PAUSED)},
        "queue_lag_seconds": (utcnow() - oldest_outbox).total_seconds() if oldest_outbox else 0,
    }
