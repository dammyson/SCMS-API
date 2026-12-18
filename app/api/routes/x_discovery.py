"""X discovery: monitored X accounts, discovered posts, manual runs, status/usage and the polling switch.

Discovered posts feed the editorial pipeline as source material only. Nothing here publishes.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy import func, select

from app.api.deps import DB, get_or_404, require
from app.core.errors import AppError, ValidationFailed, version_conflict
from app.core.pagination import paginate
from app.core.rbac import P
from app.domain.states import StoryState
from app.models import Source, Story, StoryItem, User, XAccount, XPost
from app.schemas import (
    JobAccepted,
    Page,
    XAccountIds,
    XAccountIn,
    XAccountOut,
    XAccountPatch,
    XDiscoveryStatus,
    XMonitoringIn,
    XMonitoringOut,
    XPostOut,
    XUsageDay,
    XVerifyResult,
)
from app.services import x_discovery as xd
from app.workers.registry import create_job, emit, relay_after_commit

router = APIRouter(prefix="/x", tags=["x-discovery"])

Read = Annotated[User, Depends(require(P.sources_read))]
Write = Annotated[User, Depends(require(P.sources_write))]


def _account_out(db, accts: list[XAccount]) -> list[XAccountOut]:
    ids = [a.id for a in accts]
    counts = dict(db.execute(select(XPost.account_id, func.count(XPost.id)).where(XPost.account_id.in_(ids))
                             .group_by(XPost.account_id)).all()) if ids else {}
    out = []
    for a in accts:
        src = db.get(Source, a.source_id)
        out.append(XAccountOut(
            id=a.id, username=a.username, profile_url=f"https://x.com/{a.username}", display_name=a.display_name,
            x_user_id=a.x_user_id, verified_type=a.verified_type, protected=a.protected, status=a.status,
            verified_at=a.verified_at, verification_error=a.verification_error, enabled=a.enabled,
            source_id=a.source_id, tier=src.tier, sport_id=src.sport_id, since_id=a.since_id,
            last_polled_at=a.last_polled_at, last_error=a.last_error, notes=a.notes, posts=counts.get(a.id, 0),
            version=a.version, created_at=a.created_at))
    return out


def _accounts(db, ids: list[uuid.UUID] | None) -> list[XAccount]:
    q = select(XAccount).order_by(XAccount.username_key)
    if ids:
        q = q.where(XAccount.id.in_(ids))
    rows = list(db.scalars(q))
    if ids and len(rows) != len(set(ids)):
        raise ValidationFailed("Some account ids don't exist.", code="X_ACCOUNT_UNKNOWN")
    return rows


# --- accounts ---------------------------------------------------------------------------------

@router.get("/accounts", response_model=list[XAccountOut], summary="List monitored X accounts")
def list_accounts(db: DB, _: Read, enabled: bool | None = None, status: str | None = None):
    q = select(XAccount).order_by(XAccount.username_key)
    if enabled is not None:
        q = q.where(XAccount.enabled.is_(enabled))
    if status:
        q = q.where(XAccount.status == status)
    return _account_out(db, list(db.scalars(q)))


@router.post("/accounts", response_model=XAccountOut, status_code=201, summary="Add an X account to monitor",
             description="Added disabled with status `pending`. Verify it (POST /x/accounts/{id}/verify) "
                         "before enabling it.")
def add_account(body: XAccountIn, db: DB, user: Write):
    acct = xd.create_account(db, username=body.username, tier=body.tier, sport_id=body.sport_id,
                             notes=body.notes, actor_id=user.id)
    db.commit()
    return _account_out(db, [acct])[0]


@router.post("/accounts/defaults", response_model=list[XAccountOut], summary="Add the starter sports accounts",
             description="Adds @espn, @SkySportsNews, @FabrizioRomano, @BleacherReport, @SportsCenter, @NBA, @NFL "
                         "and @ChampionsLeague (disabled, pending verification). Existing ones are skipped.")
def add_defaults(db: DB, user: Write):
    xd.seed_default_accounts(db, actor_id=user.id)
    db.commit()
    return _account_out(db, _accounts(db, None))


@router.post("/accounts/verify", response_model=list[XVerifyResult], summary="Verify accounts on X",
             description="One X user lookup for up to 100 accounts (billed as user reads). Accounts that don't "
                         "exist, are suspended or protected get that status and are disabled.")
def verify_many(body: XAccountIds, db: DB, user: Write):
    accts = _accounts(db, body.account_ids)
    if not accts:
        return []
    try:
        res = xd.verify_accounts(db, accts, actor_id=user.id)
    except AppError:
        db.rollback()
        raise
    db.commit()
    return res


@router.get("/accounts/{account_id}", response_model=XAccountOut, summary="Get a monitored X account")
def get_account(account_id: uuid.UUID, db: DB, _: Read):
    return _account_out(db, [get_or_404(db, XAccount, account_id, "X account")])[0]


@router.patch("/accounts/{account_id}", response_model=XAccountOut,
              summary="Edit, enable or disable a monitored X account")
def patch_account(account_id: uuid.UUID, body: XAccountPatch, db: DB, user: Write):
    acct = get_or_404(db, XAccount, account_id, "X account")
    if body.expected_version != acct.version:
        raise version_conflict("X account")
    xd.update_account(db, acct, body.model_dump(exclude_unset=True, exclude={"expected_version"}), user.id)
    db.commit()
    return _account_out(db, [acct])[0]


@router.delete("/accounts/{account_id}", status_code=204, summary="Stop monitoring an X account",
               description="Posts already discovered, and stories built from them, are kept.")
def delete_account(account_id: uuid.UUID, db: DB, user: Write):
    xd.delete_account(db, get_or_404(db, XAccount, account_id, "X account"), user.id)
    db.commit()
    return Response(status_code=204)


@router.post("/accounts/{account_id}/verify", response_model=XVerifyResult, summary="Verify one account on X")
def verify_one(account_id: uuid.UUID, db: DB, user: Write):
    acct = get_or_404(db, XAccount, account_id, "X account")
    try:
        res = xd.verify_accounts(db, [acct], actor_id=user.id)
    except AppError:
        db.rollback()
        raise
    db.commit()
    return res[0]


# --- discovery ----------------------------------------------------------------------------------

@router.post("/discovery/run", response_model=JobAccepted, status_code=202, summary="Discover new posts now",
             description="Collects new posts from enabled, verified accounts (or the ones given), whether or not "
                         "automated monitoring is on. Budget and rate limits still apply. Never publishes.")
def run_discovery(body: XAccountIds, db: DB, user: Write):
    if body.account_ids:
        _accounts(db, body.account_ids)
    job = create_job(db, "x_discovery", entity_type="x_discovery", requested_by=user.id)
    emit(db, "x.discover", {"job_id": job.id, "actor_id": user.id,
                            "account_ids": [str(a) for a in body.account_ids or []]})
    db.commit()
    relay_after_commit()
    return JobAccepted(job_id=job.id)


@router.get("/discovery/status", response_model=XDiscoveryStatus, summary="Discovery status, budget and usage")
def discovery_status(db: DB, _: Read):
    return xd.status(db)


@router.get("/discovery/usage", response_model=list[XUsageDay], summary="X API usage by day (UTC)")
def discovery_usage(db: DB, _: Read, days: int = Query(default=30, ge=1, le=90)):
    return xd.usage_by_day(db, days)


@router.get("/discovery/monitoring", response_model=XMonitoringOut, summary="Automated monitoring state")
def get_monitoring(db: DB, _: Read):
    return xd.monitoring_state(db)


@router.post("/discovery/monitoring", response_model=XMonitoringOut,
             summary="Switch automated monitoring on or off",
             description="Off by default. When on, the scheduler collects every `interval_minutes`.")
def set_monitoring(body: XMonitoringIn, db: DB, user: Annotated[User, Depends(require(P.automation_manage))]):
    out = xd.set_monitoring(db, enabled=body.enabled, interval_minutes=body.interval_minutes, actor_id=user.id,
                            reason=body.reason)
    db.commit()
    return out


# --- discovered posts -----------------------------------------------------------------------------

def _posts_out(db, rows: list[XPost]) -> list[XPostOut]:
    item_ids = [r.source_item_id for r in rows if r.source_item_id]
    story_of = dict(db.execute(
        select(StoryItem.item_id, StoryItem.story_id).join(Story, Story.id == StoryItem.story_id)
        .where(StoryItem.item_id.in_(item_ids), Story.state != StoryState.merged)).all()) if item_ids else {}
    out = []
    for r in rows:
        o = XPostOut.model_validate(r)
        o.story_id = story_of.get(r.source_item_id)
        out.append(o)
    return out


@router.get("/posts", response_model=Page[XPostOut], summary="List and filter discovered posts",
            description="Newest discovered first.")
def list_posts(db: DB, _: Read, limit: int | None = None, cursor: str | None = None,
               account_id: uuid.UUID | None = None,
               username: str | None = Query(default=None, max_length=16),
               q: str | None = Query(default=None, max_length=200, description="Text contains"),
               published_after: datetime | None = None, published_before: datetime | None = None,
               discovered_after: datetime | None = None, has_media: bool | None = None,
               media_type: str | None = Query(default=None, pattern="^(photo|video|animated_gif)$"),
               min_likes: int | None = Query(default=None, ge=0),
               in_story: bool | None = Query(default=None, description="Became part of a story")):
    stmt = select(XPost)
    if account_id:
        stmt = stmt.where(XPost.account_id == account_id)
    if username:
        stmt = stmt.where(func.lower(XPost.author_username) == username.removeprefix("@").lower())
    if q:
        stmt = stmt.where(XPost.text.ilike(f"%{q}%"))
    if published_after:
        stmt = stmt.where(XPost.published_at >= published_after)
    if published_before:
        stmt = stmt.where(XPost.published_at < published_before)
    if discovered_after:
        stmt = stmt.where(XPost.discovered_at >= discovered_after)
    if has_media is not None:
        stmt = stmt.where(XPost.has_media.is_(has_media))
    if min_likes is not None:
        stmt = stmt.where(XPost.like_count >= min_likes)
    if in_story is not None:
        stmt = stmt.where(XPost.source_item_id.isnot(None) if in_story else XPost.source_item_id.is_(None))
    if media_type:
        # media is a small JSON list; filtered in Python after the cheaper filters above
        stmt = stmt.where(XPost.has_media.is_(True))
        rows = [r for r in db.scalars(stmt.order_by(XPost.created_at.desc()).limit(500))
                if any(m.get("type") == media_type for m in r.media or [])]
        return Page(items=_posts_out(db, rows[: limit or 25]), next_cursor=None)
    rows, nxt = paginate(db, stmt, XPost, limit, cursor)
    return Page(items=_posts_out(db, rows), next_cursor=nxt)


@router.get("/posts/{post_id}", response_model=XPostOut, summary="Get a discovered post")
def get_post(post_id: uuid.UUID, db: DB, _: Read):
    return _posts_out(db, [get_or_404(db, XPost, post_id, "Post")])[0]
