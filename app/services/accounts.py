"""Social account connection via server-side OAuth (no passwords)."""

from __future__ import annotations

import uuid
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.core.audit import audit
from app.core.errors import BadRequest, Conflict, NotFound
from app.core.logging import get_logger
from app.core.secrets import delete_secret, get_secret, put_secret
from app.core.security import pkce_pair, sign_oauth_state, verify_oauth_state
from app.domain.states import AccountStatus, Platform
from app.models import OAuthSession, SocialAccount
from app.models.base import utcnow
from app.providers.base import ERROR_TRANSIENT, AccountCreds, ProviderError
from app.providers.registry import auth_is_live, get_auth_provider
from app.services.publishing import cancel_unsent_for_account, ensure_fresh_token

log = get_logger(__name__)


def redirect_uri_for(platform: str) -> str:
    # A platform may pin the exact callback registered in its developer portal (e.g. X_REDIRECT_URI).
    pinned = getattr(settings, f"{platform}_redirect_uri", "") if auth_is_live(platform) else ""
    uri = pinned or f"{settings.public_base_url}{settings.api_prefix}/social-accounts/callback/{platform}"
    allow = settings.oauth_redirect_allowlist
    if allow and uri not in allow:
        raise BadRequest("Redirect URI is not on the allowlist.", code="REDIRECT_NOT_ALLOWED")
    return uri


def start_connect(db: Session, platform: str, user_id: uuid.UUID) -> dict:
    if platform not in {p.value for p in Platform}:
        raise NotFound("Unknown platform.")
    adapter = get_auth_provider(db, platform)
    if not adapter.configured:
        raise BadRequest(f"{platform} app credentials are not configured on the server.",
                         code="PROVIDER_NOT_CONFIGURED")
    redirect_uri = redirect_uri_for(platform)
    verifier, challenge = (pkce_pair() if adapter.supports_pkce else (None, None))
    sess = OAuthSession(user_id=user_id, platform=platform, env=settings.env, redirect_uri=redirect_uri,
                        expires_at=utcnow() + timedelta(seconds=settings.oauth_state_ttl_seconds))
    db.add(sess)
    db.flush()
    if verifier:
        sess.verifier_secret_ref = put_secret(db, verifier, f"oauth-verifier-{sess.id}")
    state = sign_oauth_state(sess.id, user_id, platform)
    url = adapter.authorize_url(state=state, redirect_uri=redirect_uri, code_challenge=challenge)
    audit(db, actor_id=user_id, action="social_account.connect_started", entity_type="oauth_session",
          entity_id=sess.id, summary={"platform": platform})
    return {"authorize_url": url, "expires_at": sess.expires_at.isoformat()}


def complete_connect(db: Session, platform: str, code: str, state: str) -> list[SocialAccount]:
    payload = verify_oauth_state(state, platform)
    if not payload:
        raise BadRequest("Invalid or expired OAuth state.", code="OAUTH_STATE_INVALID")
    sess = db.get(OAuthSession, uuid.UUID(payload["sid"]))
    if (not sess or sess.used_at or sess.expires_at < utcnow() or str(sess.user_id) != payload["uid"]
            or sess.env != settings.env or sess.platform != platform):
        raise BadRequest("OAuth session is invalid, expired or already used.", code="OAUTH_STATE_INVALID")
    sess.used_at = utcnow()  # single use, even if the exchange fails
    verifier = get_secret(db, sess.verifier_secret_ref)
    delete_secret(db, sess.verifier_secret_ref)
    db.commit()
    adapter = get_auth_provider(db, platform)
    try:
        identities = adapter.exchange_code(code=code, redirect_uri=sess.redirect_uri, code_verifier=verifier)
    except ProviderError as e:
        log.warning("oauth_exchange_failed", extra={"platform": platform, "code": e.code, "detail": e.message})
        raise BadRequest(f"Authorization failed ({e.code}): {e.message}", code="OAUTH_EXCHANGE_FAILED") from e
    if not identities:
        raise BadRequest("No publishable account was granted.", code="OAUTH_NO_ACCOUNTS")
    out = []
    for ident in identities:
        acct = db.scalar(select(SocialAccount).where(SocialAccount.platform == platform,
                                                     SocialAccount.external_account_id == ident.external_id,
                                                     SocialAccount.env == settings.env))
        if not acct:
            acct = SocialAccount(platform=platform, external_account_id=ident.external_id, env=settings.env)
            db.add(acct)
            db.flush()
        acct.display_name = ident.display_name
        if ident.profile:
            acct.profile = ident.profile
        acct.token_secret_ref = put_secret(db, ident.access_token, f"acct-{acct.id}-access")
        acct.refresh_secret_ref = (put_secret(db, ident.refresh_token, f"acct-{acct.id}-refresh")
                                   if ident.refresh_token else None)
        acct.granted_scopes = ident.scopes
        acct.expires_at = utcnow() + timedelta(seconds=ident.expires_in) if ident.expires_in else None
        acct.status, acct.last_error, acct.connected_by = AccountStatus.active, None, sess.user_id
        acct.last_health_check_at = utcnow()
        acct.version += 1
        audit(db, actor_id=sess.user_id, action="social_account.connected", entity_type="social_account",
              entity_id=acct.id, summary={"platform": platform, "display_name": ident.display_name,
                                          "scopes": ident.scopes})
        out.append(acct)
    return out


def disconnect(db: Session, acct: SocialAccount, actor_id: uuid.UUID) -> dict:
    revoked = False
    adapter = get_auth_provider(db, acct.platform)
    if adapter.supports_revoke and acct.token_secret_ref:
        try:
            revoked = adapter.revoke(AccountCreds(acct.external_account_id, get_secret(db, acct.token_secret_ref)))
        except ProviderError:
            revoked = False
    cancelled = cancel_unsent_for_account(db, acct.id, actor_id, "account disconnected")
    delete_secret(db, acct.token_secret_ref)
    delete_secret(db, acct.refresh_secret_ref)
    acct.token_secret_ref = acct.refresh_secret_ref = None
    acct.status = AccountStatus.disconnected
    acct.version += 1
    audit(db, actor_id=actor_id, action="social_account.disconnected", entity_type="social_account",
          entity_id=acct.id, summary={"revoked": revoked, "cancelled_jobs": cancelled})
    return {"revoked": revoked, "cancelled_jobs": cancelled}


def set_paused(db: Session, acct: SocialAccount, paused: bool, actor_id: uuid.UUID, reason: str | None) -> None:
    if acct.status == AccountStatus.disconnected:
        raise Conflict("Account is disconnected; reconnect it instead.", code="INVALID_STATE")
    if not paused and acct.status != AccountStatus.paused:
        raise Conflict("Account is not paused.", code="INVALID_STATE")
    acct.status = AccountStatus.paused if paused else AccountStatus.active
    acct.version += 1
    audit(db, actor_id=actor_id, action="social_account.paused" if paused else "social_account.resumed",
          entity_type="social_account", entity_id=acct.id, summary={"reason": reason})


def _mark_auth_error(db: Session, acct: SocialAccount, e: ProviderError) -> None:
    acct.status, acct.last_error = AccountStatus.auth_error, f"{e.code}: {e.message}"[:500]
    acct.version += 1
    audit(db, actor_id=None, action="social_account.auth_error", entity_type="social_account",
          entity_id=acct.id, summary={"error_code": e.code})


def verify(db: Session, acct: SocialAccount, actor_id: uuid.UUID | None) -> dict:
    """Read-only check that the stored token still works (refreshing it first if due). Never posts."""
    if acct.status == AccountStatus.disconnected or not acct.token_secret_ref:
        raise Conflict("Account is disconnected; reconnect it instead.", code="INVALID_STATE")
    adapter = get_auth_provider(db, acct.platform)
    refreshed, identity, error = False, None, None
    try:
        refreshed = ensure_fresh_token(db, acct)
        identity = adapter.whoami(AccountCreds(acct.external_account_id, get_secret(db, acct.token_secret_ref)))
    except ProviderError as e:
        error = e
    db.refresh(acct)
    acct.last_health_check_at = utcnow()
    if error is None and identity is not None and identity.external_id != acct.external_account_id:
        error = ProviderError("auth", "ACCOUNT_MISMATCH", "token belongs to a different account")
    if error is None:
        if identity:
            acct.display_name = identity.display_name or acct.display_name
            if identity.profile:
                acct.profile = identity.profile
        if acct.status == AccountStatus.auth_error:
            acct.status = AccountStatus.active
            acct.version += 1
        acct.last_error = None
    elif error.kind != ERROR_TRANSIENT:
        _mark_auth_error(db, acct, error)
    audit(db, actor_id=actor_id, action="social_account.verified", entity_type="social_account",
          entity_id=acct.id, summary={"ok": error is None, "refreshed": refreshed,
                                      "error_code": error.code if error else None})
    return {"ok": error is None, "checked": identity is not None or error is not None,
            "refreshed": refreshed, "identity": identity.display_name if identity else None,
            "error_code": error.code if error else None, "message": error.message if error else None}


def refresh_expiring_tokens(db: Session, limit: int = 100) -> dict:
    """Periodic: renew access tokens before they lapse so accounts stay usable between posts."""
    horizon = utcnow() + timedelta(seconds=settings.token_refresh_ahead_seconds)
    due = db.scalars(select(SocialAccount).where(
        SocialAccount.env == settings.env,
        SocialAccount.status.in_([AccountStatus.active, AccountStatus.paused]),
        SocialAccount.refresh_secret_ref.isnot(None),
        SocialAccount.expires_at.isnot(None), SocialAccount.expires_at <= horizon,
    ).order_by(SocialAccount.expires_at).limit(limit)).all()
    out = {"refreshed": 0, "failed": 0, "skipped": 0}
    for acct in due:
        try:
            out["refreshed" if ensure_fresh_token(db, acct) else "skipped"] += 1
        except ProviderError as e:
            db.rollback()
            if e.kind == ERROR_TRANSIENT:
                out["skipped"] += 1
                continue
            acct = db.get(SocialAccount, acct.id)
            _mark_auth_error(db, acct, e)
            db.commit()
            out["failed"] += 1
            log.warning("token_refresh_failed", extra={"account_id": str(acct.id), "code": e.code})
    return out
