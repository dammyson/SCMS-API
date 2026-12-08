from __future__ import annotations

from fastapi import APIRouter
from sqlalchemy import select

from app.api.deps import DB
from app.config import settings
from app.core.audit import audit
from app.core.errors import BadRequest, NotFound, RateLimited, Unauthenticated
from app.core.redis import incr_window
from app.core.security import create_access_token, hash_password, sha256_hex, verify_password
from app.domain.states import UserStatus
from app.models import AuditEvent, User
from app.models.base import utcnow
from app.schemas import AcceptInviteIn, InvitePreviewOut, LoginIn, TokenOut

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/login", response_model=TokenOut)
def login(body: LoginIn, db: DB):
    if incr_window(f"login:{body.email.lower()}", 900) > 10:
        raise RateLimited("Too many login attempts; try again later.")
    user = db.scalar(select(User).where(User.email == body.email.lower()))
    if not verify_password(body.password, user.password_hash if user else None) or user.status != UserStatus.active:
        raise Unauthenticated("Invalid email or password.")
    user.last_login_at = utcnow()
    audit(db, actor_id=user.id, action="user.login", entity_type="user", entity_id=user.id)
    db.commit()
    return TokenOut(access_token=create_access_token(user.id), expires_in=settings.access_token_ttl_minutes * 60)


@router.post("/accept-invite", response_model=TokenOut)
def accept_invite(body: AcceptInviteIn, db: DB):
    user = db.scalar(select(User).where(User.invite_token_hash == sha256_hex(body.token)))
    if not user or user.status != UserStatus.invited or not user.invite_expires_at \
            or user.invite_expires_at < utcnow():
        raise BadRequest("Invite is invalid or expired.", code="INVITE_INVALID")
    user.password_hash = hash_password(body.password)
    user.invite_token_hash, user.invite_expires_at = None, None
    user.status = UserStatus.active
    user.last_login_at = utcnow()  # accepting signs them in
    if body.name:
        user.name = body.name
    user.version += 1
    audit(db, actor_id=user.id, action="user.activated", entity_type="user", entity_id=user.id)
    db.commit()
    return TokenOut(access_token=create_access_token(user.id), expires_in=settings.access_token_ttl_minutes * 60)


@router.get("/invites/{token}", response_model=InvitePreviewOut)
def preview_invite(token: str, db: DB):
    """What the invite page shows before the invitee sets a password. The token is the credential,
    so this reveals nothing to someone who doesn't already hold it."""
    if not 10 <= len(token) <= 200 or incr_window(f"invite-preview:{sha256_hex(token)[:16]}", 900) > 30:
        raise NotFound("Invite not found.", code="INVITE_INVALID")
    user = db.scalar(select(User).where(User.invite_token_hash == sha256_hex(token)))
    if not user:
        raise NotFound("Invite not found.", code="INVITE_INVALID")
    expired = user.status != UserStatus.invited or not user.invite_expires_at or user.invite_expires_at < utcnow()
    if expired:
        raise BadRequest("Invite is invalid or expired.", code="INVITE_INVALID")
    event = db.scalar(select(AuditEvent).where(AuditEvent.action == "user.invited", AuditEvent.entity_id == user.id)
                      .order_by(AuditEvent.created_at.desc()).limit(1))
    inviter = db.get(User, event.actor_id) if event and event.actor_id else None
    return InvitePreviewOut(email=user.email, name=user.name, roles=[r.name for r in user.roles],
                            expires_at=user.invite_expires_at, invited_by=inviter.name if inviter else None)
