"""Facebook Page and Instagram credentials provisioned in the environment (no OAuth flow).

* ``check_credentials``: read-only checks against the Graph API. Reports token type, validity,
  expiry, granted permissions, the account each token reaches, Instagram's publishing quota and
  what can be published. It never posts and never returns, prints or logs a token.
* ``connect_env_accounts``: registers the checked Page and Instagram account as social accounts
  whose tokens are *references* to the environment (``env:FACEBOOK_PAGE_ACCESS_TOKEN`` …), so the
  existing approval → schedule → publish pipeline can deliver to them.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.core.audit import audit
from app.core.secrets import delete_secret, get_secret
from app.domain.states import AccountStatus
from app.models import SocialAccount
from app.models.base import utcnow
from app.providers.base import AccountCreds, ProviderError
from app.providers.meta import FacebookPageAdapter, InstagramAdapter, _auth, _client, is_public_https, meta_call
from app.storage import cloudinary
from app.storage.base import get_storage

FB_REQUIRED = ["pages_manage_posts", "pages_read_engagement"]
IG_REQUIRED_FB_LOGIN = ["instagram_basic", "instagram_content_publish"]
IG_REQUIRED_IG_LOGIN = ["instagram_business_basic", "instagram_business_content_publishing"]
NOT_IN_SPEC = "not enabled: the publishing spec covers single-image posts only"


def _err(e: Exception) -> dict:
    if isinstance(e, ProviderError):
        return {"code": e.code, "message": e.message}
    return {"code": "CHECK_FAILED", "message": type(e).__name__}


def _when(epoch: int | None) -> str | None:
    """Graph reports 0 for 'never expires'."""
    return datetime.fromtimestamp(epoch, UTC).isoformat() if epoch else None


def _inspect(c: httpx.Client, token: str, inspector: str | None) -> dict[str, Any]:
    """debug_token: what kind of token this is, for which app, which permissions, until when."""
    data = meta_call(c, "GET", f"https://graph.facebook.com/{settings.meta_graph_version}/debug_token",
                     final=False, retries=2, params={"input_token": token},
                     headers=_auth(inspector or token)).json().get("data") or {}
    granular = {g.get("scope"): [str(t) for t in g.get("target_ids") or []]
                for g in data.get("granular_scopes") or [] if g.get("scope")}
    info = {
        "valid": bool(data.get("is_valid")),
        "type": data.get("type"),
        "app_id_matches": (str(data.get("app_id")) == settings.meta_app_id) if settings.meta_app_id else None,
        "expires_at": _when(data.get("expires_at")),
        "never_expires": data.get("expires_at") == 0,
        "data_access_expires_at": _when(data.get("data_access_expires_at")),
        "scopes": sorted(data.get("scopes") or []),
        "granular_targets": granular,
    }
    if isinstance(data.get("error"), dict):
        info["error"] = {"code": str(data["error"].get("code")), "message": str(data["error"].get("message"))[:200]}
    return info


def _scope_problems(info: dict, required: list[str], target: str, label: str) -> list[str]:
    problems = []
    missing = [s for s in required if s not in info["scopes"]]
    if missing:
        problems.append(f"{label} token is missing permission(s): {', '.join(missing)}")
    for s in required:
        ids = info["granular_targets"].get(s)
        if ids and target not in ids:
            problems.append(f"{label} token's {s} permission does not cover account {target}")
    return problems


def _token_problems(info: dict, label: str) -> list[str]:
    out = []
    if not info["valid"]:
        why = (info.get("error") or {}).get("message")
        out.append(f"{label} token is invalid or expired" + (f": {why}" if why else ""))
    if info.get("app_id_matches") is False:
        out.append(f"{label} token was issued for a different Meta app than META_APP_ID")
    if info["expires_at"] and datetime.fromisoformat(info["expires_at"]) < datetime.now(UTC) + timedelta(days=7):
        out.append(f"{label} token expires soon ({info['expires_at']})")
    return out


def _storage_public() -> bool:
    try:
        return is_public_https(get_storage().signed_get_url("healthcheck/probe.jpg", ttl=60))
    except Exception:  # noqa: BLE001 - storage misconfigured counts as not public
        return False


def _media_public() -> bool:
    """Instagram can download our images: storage is public, or Cloudinary hosts a public copy."""
    return _storage_public() or bool(cloudinary.ping().get("ok"))


def _check_facebook(c: httpx.Client, inspector: str | None) -> dict:
    page_id, token = settings.facebook_page_id, get_secret(None, settings.facebook_page_token_ref)
    out: dict[str, Any] = {"configured": bool(page_id and token), "account_id": page_id or None,
                           "host": "graph.facebook.com", "token": None, "account": None, "problems": [],
                           "capabilities": {}}
    if not out["configured"]:
        out["problems"].append("Set FACEBOOK_PAGE_ID and FACEBOOK_PAGE_ACCESS_TOKEN")
        return out
    try:
        info = _inspect(c, token, inspector)
        out["token"] = info
        out["problems"] += _token_problems(info, "Facebook Page")
        if info["type"] and info["type"] != "PAGE":
            out["problems"].append(f"FACEBOOK_PAGE_ACCESS_TOKEN is a {info['type']} token; use the Page access token")
        out["problems"] += _scope_problems(info, FB_REQUIRED, page_id, "Facebook Page")
    except ProviderError as e:
        out["problems"].append(f"Token inspection failed: {_err(e)['message']}")
    try:
        ident = FacebookPageAdapter(settings.meta_graph_version, settings.meta_app_id, None).whoami(
            AccountCreds(page_id, token))
        out["account"] = {"id": ident.external_id, "name": ident.display_name, **{
            k: v for k, v in ident.profile.items() if k in ("link", "avatar_url")}}
        if ident.external_id != page_id:
            out["problems"].append("The Page token belongs to a different Page than FACEBOOK_PAGE_ID")
    except ProviderError as e:
        out["problems"].append(f"Page lookup failed: {_err(e)['message']}")
        out["error"] = _err(e)
    scopes = (out["token"] or {}).get("scopes") or []
    reachable = out["account"] is not None and not any("different Page" in p for p in out["problems"])
    can_post = reachable and (out["token"] or {}).get("valid", False) and "pages_manage_posts" in scopes
    out["capabilities"] = {
        "text_post": can_post,
        "single_image_post": can_post,  # bytes are uploaded, so private storage works for Facebook
        "reconcile_and_metrics": reachable and "pages_read_engagement" in scopes,
    }
    out["ok"] = can_post and not out["problems"]
    return out


def _check_instagram(c: httpx.Client, inspector: str | None) -> dict:
    ig_id, token = settings.instagram_account_id, get_secret(None, settings.instagram_token_ref)
    adapter = InstagramAdapter(settings.meta_graph_version, settings.instagram_app_id, None,
                               host=settings.instagram_graph_host)
    base = adapter.host_for(token)
    ig_login = "graph.instagram.com" in base
    out: dict[str, Any] = {"configured": bool(ig_id and token), "account_id": ig_id or None,
                           "host": base.split("/")[2], "login": "instagram" if ig_login else "facebook",
                           "token": None, "account": None, "quota": None, "problems": [], "capabilities": {}}
    if not out["configured"]:
        out["problems"].append("Set INSTAGRAM_ACCOUNT_ID and INSTAGRAM_ACCESS_TOKEN")
        return out
    required = IG_REQUIRED_IG_LOGIN if ig_login else IG_REQUIRED_FB_LOGIN
    if not ig_login:  # debug_token only understands Facebook-Login tokens
        try:
            info = _inspect(c, token, inspector)
            out["token"] = info
            out["problems"] += _token_problems(info, "Instagram")
            out["problems"] += _scope_problems(info, required, ig_id, "Instagram")
        except ProviderError as e:
            out["problems"].append(f"Token inspection failed: {_err(e)['message']}")
    try:
        ident = adapter.whoami(AccountCreds(ig_id, token))
        out["account"] = {"id": ident.external_id, "username": ident.profile.get("username"),
                          "name": ident.profile.get("name")}
        if ident.external_id != ig_id:
            out["problems"].append("The Instagram token belongs to a different account than INSTAGRAM_ACCOUNT_ID")
    except ProviderError as e:
        out["problems"].append(f"Instagram account lookup failed: {_err(e)['message']}")
        out["error"] = _err(e)
    if out["account"]:
        try:
            q = meta_call(c, "GET", f"{base}/{ig_id}/content_publishing_limit", final=False, retries=2,
                          headers=_auth(token), params={"fields": "config,quota_usage"}).json()
            row = (q.get("data") or [{}])[0]
            out["quota"] = {"used_last_24h": row.get("quota_usage"),
                            "limit_24h": (row.get("config") or {}).get("quota_total")}
        except ProviderError as e:
            out["problems"].append(f"Publishing quota check failed: {_err(e)['message']}")
    media_public = _media_public()
    if not media_public:
        out["problems"].append("Instagram needs images at a public HTTPS URL: configure Cloudinary "
                               "(CLOUDINARY_CLOUD_NAME/API_KEY/API_SECRET) or public S3/R2 storage")
    scopes = (out["token"] or {}).get("scopes")
    has_publish = (required[1] in scopes) if scopes is not None else True  # IG-Login: proven by the quota read
    reachable = out["account"] is not None and not any("different account" in p for p in out["problems"])
    can_publish = reachable and has_publish and (out["token"] is None or out["token"]["valid"])
    out["capabilities"] = {
        "single_image_post": can_publish and media_public,
        "token_and_account_ready": can_publish,
        "public_media_urls": media_public,
        "carousel": NOT_IN_SPEC,
        "reels": NOT_IN_SPEC,
    }
    out["ok"] = can_publish and media_public and not out["problems"]
    return out


def check_credentials() -> dict:
    """Read-only Meta credential check. Never posts; never includes token values."""
    inspector = get_secret(None, settings.meta_system_user_token_ref)
    with _client() as c:
        fb = _check_facebook(c, inspector)
        ig = _check_instagram(c, inspector)
    return {"graph_api_version": settings.meta_graph_version, "app_id_configured": bool(settings.meta_app_id),
            "system_user_token_configured": bool(inspector), "checked_at": utcnow().isoformat(),
            "media_host": {"storage_public": _storage_public(), "cloudinary": cloudinary.ping()},
            "facebook": fb, "instagram": ig}


def connect_env_accounts(db: Session, actor_id: uuid.UUID | None) -> dict:
    """Register the environment-provisioned Page and Instagram account for publishing.

    Only accounts whose token reached the configured account are registered. Their tokens stay in
    the environment; the account row holds an ``env:`` reference.
    """
    report = check_credentials()
    connected = []
    for platform, ref in (("facebook", settings.facebook_page_token_ref),
                          ("instagram", settings.instagram_token_ref)):
        r = report[platform]
        acc = r.get("account")
        if not acc or acc.get("id") != r.get("account_id"):
            continue
        tok = r.get("token") or {}
        acct = db.scalar(select(SocialAccount).where(SocialAccount.platform == platform,
                                                     SocialAccount.external_account_id == acc["id"],
                                                     SocialAccount.env == settings.env))
        if acct is None:
            acct = SocialAccount(platform=platform, external_account_id=acc["id"], env=settings.env)
            db.add(acct)
        else:
            for old in (acct.token_secret_ref, acct.refresh_secret_ref):
                if old and old != ref:
                    delete_secret(db, old)
            acct.version = (acct.version or 0) + 1
        acct.token_secret_ref, acct.refresh_secret_ref = ref, None
        acct.display_name = (f"@{acc['username']}" if acc.get("username") else acc.get("name")) or acc["id"]
        acct.profile = {"name": acc.get("name"), "username": acc.get("username"), "avatar_url": acc.get("avatar_url")}
        acct.granted_scopes = tok.get("scopes") or []
        acct.expires_at = datetime.fromisoformat(tok["expires_at"]) if tok.get("expires_at") else None
        acct.status = AccountStatus.active if r.get("ok") or (
            platform == "instagram" and r["capabilities"].get("token_and_account_ready")) else AccountStatus.auth_error
        acct.last_error = "; ".join(r["problems"])[:500] or None
        acct.last_health_check_at = utcnow()
        acct.connected_by = actor_id
        db.flush()
        audit(db, actor_id=actor_id, action="social_account.connected", entity_type="social_account",
              entity_id=acct.id, summary={"platform": platform, "via": "environment credentials",
                                          "status": acct.status})
        connected.append({"id": str(acct.id), "platform": platform, "display_name": acct.display_name,
                          "status": acct.status, "problems": r["problems"]})
    return {"accounts": connected, "check": report}


def dry_run(db: Session, revision_id: uuid.UUID | None = None) -> dict:
    """Rehearse publishing a revision to Facebook and Instagram without sending anything.

    Runs the same send-time checks as the worker (approval, policy, platform rules, image format
    and reachability) plus the read-only credential check, and returns the exact requests that
    would be made. Writes nothing and calls Meta only with GET requests.
    """
    import io

    from PIL import Image

    from app.models import Asset, Revision
    from app.services.policy import validate_revision
    from app.services.publishing import valid_approval

    rev = db.get(Revision, revision_id) if revision_id else db.scalar(
        select(Revision).where(Revision.state == "approved").order_by(Revision.created_at.desc()).limit(1))
    if rev is None:
        return {"error": "No approved revision found; pass a revision id."}
    creds = check_credentials()
    v = settings.meta_graph_version
    approved = valid_approval(db, rev) is not None
    report = validate_revision(db, rev, for_publish=True)
    variants = {x.platform: x for x in rev.variants}
    storage = get_storage()
    out: dict[str, Any] = {"revision_id": str(rev.id), "revision_number": rev.number, "headline": rev.headline,
                           "approved": approved, "nothing_sent": True, "platforms": {}}
    for platform in ("facebook", "instagram"):
        c = creds[platform]
        variant = variants.get(platform)
        blockers: list[str] = []
        if not approved:
            blockers.append("Revision is not approved with its current content")
        if variant is None:
            blockers.append(f"This revision has no {platform} version; add the platform in Content Studio")
        if not c.get("ok") and not (platform == "instagram" and c["capabilities"].get("token_and_account_ready")):
            blockers += c["problems"] or ["credentials not ready"]
        plan: dict[str, Any] = {"account": c.get("account"), "live_publishing_enabled":
                                platform in settings.publish_live_platforms or settings.publish_mode == "live"}
        if variant is not None:
            blockers += [f"{i.code}: {i.message}" for i in report.issues
                         if i.severity == "block" and i.platform in (None, platform)]
            media = []
            for aid in variant.media_asset_ids or []:
                a = db.get(Asset, uuid.UUID(str(aid)))
                data = storage.get(a.object_key) if a else None
                if not data:
                    blockers.append(f"Image {aid} is missing from storage")
                    continue
                with Image.open(io.BytesIO(data)) as im:
                    size = im.size
                    if platform == "instagram" and a.mime != "image/jpeg":
                        buf = io.BytesIO()
                        im.convert("RGB").save(buf, format="JPEG", quality=92)
                        note = f"PNG converted to JPEG ({len(buf.getvalue()) // 1024} KB)"
                    else:
                        note = f"{a.mime} ({len(data) // 1024} KB)"
                url = storage.signed_get_url(a.object_key, ttl=60)
                public = is_public_https(url)
                host = "storage" if public else None
                if platform == "instagram" and not public and cloudinary.configured():
                    public, host = bool(cloudinary.ping().get("ok")), "cloudinary (uploaded at send time)"
                media.append({"asset_id": str(aid), "size": f"{size[0]}x{size[1]}", "format": note,
                              "public_url": public, "public_host": host})
            from app.providers.meta import FacebookPageAdapter, InstagramAdapter
            adapter = FacebookPageAdapter(v, "", None) if platform == "facebook" else InstagramAdapter(v, "", None)
            blockers += adapter.validate(variant.caption, [None] * len(media))  # type: ignore[list-item]
            if platform == "instagram" and media and not media[0]["public_url"]:
                blockers.append("Image URL is not public HTTPS, so Instagram could not download it "
                                "(configure Cloudinary or public S3/R2 storage)")
            target = c.get("account_id")
            if platform == "facebook":
                requests = [{"method": "POST", "endpoint": f"/{v}/{target}/photos" if media else f"/{v}/{target}/feed",
                             "fields": {"message": variant.caption, **({"source": "image upload",
                                        "alt_text_custom": variant.alt_text} if media else {})}}]
            else:
                requests = [
                    {"method": "POST", "endpoint": f"/{v}/{target}/media",
                     "fields": {"image_url": "<signed public URL of the JPEG>", "caption": variant.caption,
                                "alt_text": variant.alt_text}},
                    {"method": "GET", "endpoint": f"/{v}/<container-id>?fields=status_code",
                     "fields": {"until": "FINISHED"}},
                    {"method": "POST", "endpoint": f"/{v}/{target}/media_publish",
                     "fields": {"creation_id": "<container-id>"}}]
            plan.update({"caption": variant.caption, "caption_length": len(variant.caption), "media": media,
                         "requests_that_would_be_sent": requests})
            if platform == "instagram":
                plan["quota"] = c.get("quota")
        plan["blockers"] = list(dict.fromkeys(blockers))
        plan["would_publish"] = not plan["blockers"]
        out["platforms"][platform] = plan
    db.rollback()
    return out
