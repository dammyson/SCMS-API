from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select, text

from app.api.deps import DB, get_or_404, require
from app.config import settings
from app.core.audit import audit
from app.core.errors import Conflict, ValidationFailed, version_conflict
from app.core.pagination import paginate
from app.core.rbac import ROLE_PERMISSIONS, P
from app.core.redis import get_redis
from app.core.security import random_token, sha256_hex
from app.domain.states import AccountStatus, DeliveryState, UserStatus
from app.models import (
    AuditEvent,
    AutomationRule,
    League,
    OutboxEvent,
    PublishJob,
    Role,
    SocialAccount,
    Source,
    Sport,
    User,
    UserPermission,
)
from app.models.base import utcnow
from app.providers.registry import live_platforms
from app.schemas import (
    AuditEventOut,
    AutomationRuleIn,
    AutomationRuleOut,
    AutomationRulePatch,
    AutopostIn,
    BrandOut,
    BrandPatch,
    InviteIn,
    InviteOut,
    LeagueOut,
    Page,
    SportOut,
    UserOut,
    UserPatch,
)
from app.services import analytics as analytics_svc
from app.services import automation, insights
from app.services.editorial import get_brand

router = APIRouter(tags=["admin"])
health_router = APIRouter(tags=["health"])


# --- users & audit -------------------------------------------------------------------------------

def _roles(db, names: list[str]) -> list[Role]:
    roles = list(db.scalars(select(Role).where(Role.name.in_(names))))
    unknown = set(names) - {r.name for r in roles}
    if unknown:
        raise ValidationFailed(f"Unknown roles: {sorted(unknown)}", code="UNKNOWN_ROLE")
    return roles


@router.get("/users", response_model=Page[UserOut])
def list_users(db: DB, _: Annotated[User, Depends(require(P.users_manage))], limit: int | None = None,
               cursor: str | None = None, status: str | None = None):
    q = select(User)
    if status:
        q = q.where(User.status == status)
    rows, nxt = paginate(db, q, User, limit, cursor)
    return Page(items=[UserOut.model_validate(u) for u in rows], next_cursor=nxt)


@router.post("/users/invite", response_model=InviteOut, status_code=201)
def invite(body: InviteIn, db: DB, admin: Annotated[User, Depends(require(P.users_manage))]):
    if db.scalar(select(User.id).where(User.email == body.email.lower())):
        raise Conflict("A user with this email exists.", code="USER_EXISTS")
    token = random_token()
    user = User(email=body.email.lower(), name=body.name, status=UserStatus.invited,
                invite_token_hash=sha256_hex(token),
                invite_expires_at=utcnow() + timedelta(hours=settings.invite_ttl_hours))
    user.roles = _roles(db, body.roles)
    db.add(user)
    db.flush()
    audit(db, actor_id=admin.id, action="user.invited", entity_type="user", entity_id=user.id,
          summary={"email": user.email, "roles": body.roles})
    db.commit()
    return InviteOut(user=UserOut.model_validate(user), invite_token=token, expires_at=user.invite_expires_at)


@router.patch("/users/{user_id}", response_model=UserOut)
def patch_user(user_id: uuid.UUID, body: UserPatch, db: DB, admin: Annotated[User, Depends(require(P.users_manage))]):
    user = get_or_404(db, User, user_id, "User")
    if body.expected_version != user.version:
        raise version_conflict("User")
    before = {"status": user.status, "roles": [r.name for r in user.roles]}
    if body.status:
        if user.id == admin.id and body.status == UserStatus.disabled:
            raise Conflict("You cannot disable yourself.", code="SELF_DISABLE")
        if user.status == UserStatus.invited and body.status == UserStatus.active:
            raise Conflict("Invited users activate by accepting their invite.", code="INVALID_STATE")
        user.status = body.status
    if body.name is not None:
        user.name = body.name
    if body.roles is not None:
        if user.id == admin.id and "admin" not in body.roles:
            raise Conflict("You cannot remove your own admin role.", code="SELF_DEMOTE")
        user.roles = _roles(db, body.roles)
    if body.extra_permissions is not None:
        valid = {p.value for p in P}
        bad = set(body.extra_permissions) - valid
        if bad:
            raise ValidationFailed(f"Unknown permissions: {sorted(bad)}")
        user.explicit_permissions = [UserPermission(permission=p) for p in sorted(set(body.extra_permissions))]
    user.version += 1
    audit(db, actor_id=admin.id, action="user.updated", entity_type="user", entity_id=user.id,
          summary={"before": before, "after": {"status": user.status, "roles": [r.name for r in user.roles],
                                               "extra_permissions": body.extra_permissions}})
    db.commit()
    return user


@router.get("/roles")
def list_roles(_: Annotated[User, Depends(require(P.users_manage))]):
    return {name: sorted(perms) for name, perms in ROLE_PERMISSIONS.items()}


@router.get("/audit-events", response_model=Page[AuditEventOut])
def audit_events(db: DB, _: Annotated[User, Depends(require(P.audit_read))], limit: int | None = None,
                 cursor: str | None = None, actor_id: uuid.UUID | None = None, action: str | None = None,
                 entity_type: str | None = None, entity_id: uuid.UUID | None = None,
                 from_: Annotated[datetime | None, Query(alias="from")] = None, to: datetime | None = None):
    q = select(AuditEvent)
    if actor_id:
        q = q.where(AuditEvent.actor_id == actor_id)
    if action:
        q = q.where(AuditEvent.action == action)
    if entity_type:
        q = q.where(AuditEvent.entity_type == entity_type)
    if entity_id:
        q = q.where(AuditEvent.entity_id == entity_id)
    if from_:
        q = q.where(AuditEvent.created_at >= from_)
    if to:
        q = q.where(AuditEvent.created_at < to)
    rows, nxt = paginate(db, q, AuditEvent, limit, cursor)
    return Page(items=[AuditEventOut.model_validate(e) for e in rows], next_cursor=nxt)


# --- brand & catalog ---------------------------------------------------------------------------------

@router.get("/brand-settings", response_model=BrandOut)
def get_brand_settings(db: DB, _: Annotated[User, Depends(require(P.dashboard_read))]):
    brand = get_brand(db)
    db.commit()
    return brand


@router.patch("/brand-settings", response_model=BrandOut)
def patch_brand(body: BrandPatch, db: DB, user: Annotated[User, Depends(require(P.brand_write))]):
    brand = get_brand(db)
    if body.expected_version != brand.version:
        raise version_conflict("Brand settings")
    changes = body.model_dump(exclude_unset=True, exclude={"expected_version"})
    if "colors" in changes:
        changes["colors"] = {**brand.colors, **changes["colors"]}
    for k, v in changes.items():
        setattr(brand, k, v)
    brand.version += 1
    audit(db, actor_id=user.id, action="brand.updated", entity_type="brand", entity_id=brand.id,
          summary={"changed": sorted(changes)})
    db.commit()
    return brand


@router.get("/sports", response_model=list[SportOut])
def sports(db: DB, _: Annotated[User, Depends(require(P.dashboard_read))]):
    return db.scalars(select(Sport).order_by(Sport.name)).all()


@router.get("/leagues", response_model=list[LeagueOut])
def leagues(db: DB, _: Annotated[User, Depends(require(P.dashboard_read))], sport_id: uuid.UUID | None = None):
    q = select(League).order_by(League.name)
    if sport_id:
        q = q.where(League.sport_id == sport_id)
    return db.scalars(q).all()


# --- automation -------------------------------------------------------------------------------------

@router.get("/automation-rules", response_model=list[AutomationRuleOut])
def list_rules(db: DB, _: Annotated[User, Depends(require(P.automation_manage))]):
    return db.scalars(select(AutomationRule).order_by(AutomationRule.created_at)).all()


@router.post("/automation-rules", response_model=AutomationRuleOut, status_code=201)
def create_rule(body: AutomationRuleIn, db: DB, user: Annotated[User, Depends(require(P.automation_manage))]):
    automation.check_mode_allowed(body.mode)
    rule = AutomationRule(**body.model_dump(exclude={"allowed_source_ids"}),
                          allowed_source_ids=[str(s) for s in body.allowed_source_ids])
    db.add(rule)
    db.flush()
    audit(db, actor_id=user.id, action="automation_rule.created", entity_type="automation_rule", entity_id=rule.id,
          summary=body.model_dump(mode="json"))
    db.commit()
    return rule


@router.patch("/automation-rules/{rule_id}", response_model=AutomationRuleOut)
def patch_rule(rule_id: uuid.UUID, body: AutomationRulePatch, db: DB,
               user: Annotated[User, Depends(require(P.automation_manage))]):
    rule = get_or_404(db, AutomationRule, rule_id, "Rule")
    if body.expected_version != rule.version:
        raise version_conflict("Rule")
    changes = body.model_dump(exclude_unset=True, exclude={"expected_version"}, mode="json")
    if "mode" in changes:
        automation.check_mode_allowed(changes["mode"])
    snapshot = {k: getattr(rule, k) for k in ("mode", "thresholds", "quotas", "platforms", "enabled",
                                              "allowed_source_ids")}
    rule.history = [*(rule.history or []), {"version": rule.version, "at": utcnow().isoformat(),
                                            **{k: (str(v) if isinstance(v, datetime) else v)
                                               for k, v in snapshot.items()}}]
    for k, v in changes.items():
        setattr(rule, k, datetime.fromisoformat(v) if k == "effective_at" and v else v)
    rule.version += 1
    audit(db, actor_id=user.id, action="automation_rule.updated", entity_type="automation_rule", entity_id=rule.id,
          summary={"changed": changes, "new_version": rule.version})
    db.commit()
    return rule


@router.get("/automation/autopost")
def get_autopost(db: DB, _: Annotated[User, Depends(require(P.automation_manage))]):
    """The owner's master switch for auto-publishing, plus automated posts still waiting to go out."""
    return {**automation.autopost_state(db), "pending_jobs": len(automation.pending_automated_jobs(db))}


@router.post("/automation/autopost")
def set_autopost(body: AutopostIn, db: DB, user: Annotated[User, Depends(require(P.automation_manage))]):
    """Switch auto-publishing on or off. Off also cancels automated posts that have not been sent."""
    out = automation.set_autopost(db, enabled=body.enabled, actor_id=user.id, reason=body.reason)
    db.commit()
    return out


@router.post("/automation-rules/{rule_id}/simulate")
def simulate_rule(rule_id: uuid.UUID, db: DB, _: Annotated[User, Depends(require(P.automation_manage))],
                  hours: int = Query(default=48, ge=1, le=24 * 14)):
    return automation.simulate(db, get_or_404(db, AutomationRule, rule_id, "Rule"), hours)


# --- analytics & health -------------------------------------------------------------------------------

@router.get("/analytics")
def analytics(db: DB, _: Annotated[User, Depends(require(P.analytics_read))],
              from_: Annotated[datetime | None, Query(alias="from")] = None, to: datetime | None = None,
              account_id: uuid.UUID | None = None):
    end = to or utcnow()
    start = from_ or end - timedelta(days=7)
    out = analytics_svc.summary(db, start, end, account_id)
    details = insights.post_details(db, [p["job_id"] for p in out["posts"]])
    for p in out["posts"]:
        p.update(details.get(p["job_id"], {}))
    return out


@router.post("/analytics/refresh")
def analytics_refresh(db: DB, _: Annotated[User, Depends(require(P.analytics_read))]):
    """Fetch the latest likes, comments, shares and reach for posts from the last 7 days (read-only)."""
    n = analytics_svc.collect_metrics(db)
    db.commit()
    return {"collected": n, "measured_at": utcnow().isoformat()}


@router.get("/usage")
def usage(db: DB, _: Annotated[User, Depends(require(P.analytics_read))],
          months: Annotated[int, Query(ge=1, le=24)] = 6):
    """AI and rendering usage by month, with estimated AI cost against the configured monthly budgets."""
    return insights.usage(db, months)


@router.get("/health/integrations")
def health_integrations(db: DB, _: Annotated[User, Depends(require(P.dashboard_read))]):
    now = utcnow()
    sources = []
    for s in db.scalars(select(Source).where(Source.enabled.is_(True), Source.kind != "manual")):
        stale_after = timedelta(seconds=s.poll_seconds * 3)
        stale = s.last_synced_at is None or now - s.last_synced_at > stale_after
        sources.append({"id": str(s.id), "name": s.name, "last_synced_at": s.last_synced_at,
                        "stale": stale, "last_error": s.last_error})
    accounts = []
    for a in db.scalars(select(SocialAccount).where(SocialAccount.env == settings.env)):
        # Tokens with a refresh token renew automatically; only warn when that can't happen.
        expiring = bool(a.expires_at and a.expires_at - now < timedelta(days=3) and not a.refresh_secret_ref)
        accounts.append({"id": str(a.id), "platform": a.platform, "display_name": a.display_name,
                         "status": a.status, "token_expiring": expiring, "expires_at": a.expires_at,
                         "healthy": a.status == AccountStatus.active, "last_error": a.last_error})
    oldest = db.scalar(select(func.min(OutboxEvent.created_at)).where(OutboxEvent.sent_at.is_(None)))
    unknown = db.scalar(select(func.count()).select_from(PublishJob).where(PublishJob.state == DeliveryState.unknown))
    failed_24h = db.scalar(select(func.count()).select_from(PublishJob).where(
        PublishJob.state == DeliveryState.failed, PublishJob.updated_at >= now - timedelta(hours=24)))
    alerts = []
    if unknown:
        alerts.append({"code": "UNKNOWN_DELIVERIES", "count": unknown})
    if failed_24h >= 3:
        alerts.append({"code": "SUSTAINED_FAILURES", "count": failed_24h})
    if oldest and (now - oldest).total_seconds() > 120:
        alerts.append({"code": "QUEUE_LAG", "seconds": (now - oldest).total_seconds()})
    alerts += [{"code": "SOURCE_STALE", "source_id": s["id"]} for s in sources if s["stale"]]
    alerts += [{"code": "TOKEN_EXPIRING", "account_id": a["id"]} for a in accounts if a["token_expiring"]]
    alerts += [{"code": "ACCOUNT_UNHEALTHY", "account_id": a["id"]} for a in accounts
               if a["status"] in (AccountStatus.auth_error,)]
    return {"checked_at": now, "publish_mode": settings.publish_mode, "rates": insights.error_rates(db),
            "live_platforms": live_platforms(), "sources": sources, "accounts": accounts,
            "queue": {"oldest_unsent_event_at": oldest, "unknown_deliveries": unknown,
                      "failed_last_24h": failed_24h}, "alerts": alerts}


@health_router.get("/health")
def liveness():
    return {"status": "ok"}


@health_router.get("/health/ready")
def readiness(db: DB):
    checks = {}
    try:
        db.execute(text("SELECT 1"))
        checks["database"] = "ok"
    except Exception:  # noqa: BLE001
        checks["database"] = "error"
    try:
        get_redis().ping()
        checks["redis"] = "ok" if settings.redis_url else "in-process (dev only)"
    except Exception:  # noqa: BLE001
        checks["redis"] = "error"
    ok = all(v != "error" for v in checks.values())
    from fastapi.responses import JSONResponse

    return JSONResponse(status_code=200 if ok else 503, content={"status": "ok" if ok else "degraded", **checks})
