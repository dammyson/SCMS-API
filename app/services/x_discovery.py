"""X discovery: monitor selected X accounts and feed their posts into the editorial pipeline.

* Accounts are added disabled and ``pending``; they can only be enabled once X confirms they exist
  and are public (:func:`verify_accounts`).
* Each run asks ``GET /2/tweets/search/recent`` for ``from:<account> -is:retweet -is:reply`` posts
  newer than the account's ``since_id`` (first run: the last few hours). The ``since_id`` only moves
  after a fully successful collection; posts are de-duplicated by post id.
* Every call is logged in ``x_api_calls`` with its estimated cost. A call that could take today's
  (UTC) estimated spend past the daily budget is not made; 429s pause discovery until X's reset
  time, and exhausted credits pause it until the next UTC day.
* Posts become ordinary source items on the account's source (kind ``x``, tier 3 unless changed),
  so facts need independent corroboration before anything is drafted, drafts are written by the AI
  from verified facts only (wording that copies a post is blocked by the policy check), media is
  kept as references only, and nothing discovered here is ever published without a person's approval.
* Automated polling stays off until switched on (``X_DISCOVERY_ENABLED`` or the API switch).
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime, time, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.core.audit import audit
from app.core.errors import AppError, Conflict, NotFound, ValidationFailed
from app.core.flags import get_flag, set_flag
from app.core.logging import get_logger, trace_id_var
from app.core.secrets import get_secret
from app.domain.states import SourceKind
from app.ingest import x_api
from app.ingest.adapters import RawItem
from app.models import Claim, IngestRun, Source, SourceItem, StoryItem, XAccount, XApiCall, XPost
from app.models.base import utcnow

log = get_logger(__name__)

FLAG = "x_discovery"
USERNAME = re.compile(r"^[A-Za-z0-9_]{1,15}$")
DEFAULT_ACCOUNTS = ["espn", "SkySportsNews", "FabrizioRomano", "BleacherReport", "SportsCenter", "NBA", "NFL",
                    "ChampionsLeague"]
_LINK = re.compile(r"https?://t\.co/\S+")


class DiscoveryStopped(Exception):
    """Stops the whole run (token rejected, rate limited, credits gone)."""


# --- switch, state and spending -------------------------------------------------------------

def _dt(v: str | None) -> datetime | None:
    return datetime.fromisoformat(v) if v else None


def _state(db: Session) -> dict:
    return get_flag(db, FLAG)


def _update_state(db: Session, **changes: Any) -> None:
    value = _state(db)
    value.update({k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in changes.items()})
    set_flag(db, FLAG, value)
    db.flush()  # the session doesn't autoflush: make a new flag row visible to the next read


def monitoring_state(db: Session) -> dict:
    s = _state(db)
    enabled = s.get("enabled")
    interval = s.get("interval_minutes") or settings.x_discovery_interval_minutes
    last = _dt(s.get("last_scheduled_run_at"))
    active = bool(settings.x_discovery_enabled if enabled is None else enabled)
    return {
        "enabled": active,
        "set_by": "switch" if enabled is not None else "env",
        "interval_minutes": int(interval),
        "changed_by": s.get("changed_by"),
        "changed_at": s.get("changed_at"),
        "last_scheduled_run_at": last,
        "next_run_at": (last + timedelta(minutes=int(interval)) if last else utcnow()) if active else None,
        "paused_until": _paused_until(db),
        "pause_reason": s.get("pause_reason") if _paused_until(db) else None,
    }


def _paused_until(db: Session) -> datetime | None:
    until = _dt(_state(db).get("paused_until"))
    return until if until and until > utcnow() else None


def set_monitoring(db: Session, *, enabled: bool, interval_minutes: int | None, actor_id: uuid.UUID,
                   reason: str | None) -> dict:
    changes: dict[str, Any] = {"enabled": enabled, "changed_by": str(actor_id), "changed_at": utcnow()}
    if interval_minutes is not None:
        changes["interval_minutes"] = interval_minutes
    if enabled and not token(db):
        raise Conflict("Set X_BEARER_TOKEN before switching on X discovery.", code="X_TOKEN_MISSING")
    _update_state(db, **changes)
    audit(db, actor_id=actor_id, action="x_discovery.monitoring_" + ("enabled" if enabled else "disabled"),
          entity_type="system_flag", entity_id=None,
          summary={"interval_minutes": monitoring_state(db)["interval_minutes"], "reason": reason})
    return monitoring_state(db)


def token(db: Session) -> str | None:
    return get_secret(db, settings.x_bearer_token_ref)


def _day_start(now: datetime | None = None) -> datetime:
    now = now or utcnow()
    return datetime.combine(now.date(), time.min, tzinfo=UTC)


def spent_since(db: Session, since: datetime) -> float:
    return float(db.scalar(select(func.coalesce(func.sum(XApiCall.estimated_cost_usd), 0.0))
                           .where(XApiCall.created_at >= since)) or 0.0)


def _budget_left(db: Session) -> float:
    return settings.x_discovery_daily_budget_usd - spent_since(db, _day_start())


def _record(db: Session, *, endpoint: str, trigger: str, account_id: uuid.UUID | None, actor_id: uuid.UUID | None,
            res: x_api.XResponse | None, err: x_api.XApiError | None = None, posts: int = 0, users: int = 0
            ) -> XApiCall:
    resp = res or (err.response if err else None)
    call = XApiCall(endpoint=endpoint, trigger=trigger, account_id=account_id, requested_by=actor_id,
                    status_code=resp.status if resp else (err.status if err else None), ok=err is None,
                    posts_read=posts, users_read=users,
                    estimated_cost_usd=round(posts * settings.x_cost_per_post_read_usd
                                             + users * settings.x_cost_per_user_read_usd, 6),
                    rate_limit_remaining=resp.rate_remaining if resp else None,
                    rate_limit_reset_at=resp.rate_reset_at if resp else None,
                    error=str(err)[:500] if err else None, trace_id=trace_id_var.get())
    db.add(call)
    if err:
        log.warning("x_api_error", extra={"endpoint": endpoint, "kind": err.kind, "status": err.status})
    return call


def _stop_for(db: Session, err: x_api.XApiError) -> None:
    """Pause discovery after errors that would only repeat, then stop the run."""
    if err.kind == "rate_limited":
        until = err.reset_at if err.reset_at and err.reset_at > utcnow() else utcnow() + timedelta(minutes=15)
        _update_state(db, paused_until=until, pause_reason="rate limited by X")
    elif err.kind == "credits":
        _update_state(db, paused_until=_day_start() + timedelta(days=1), pause_reason="X API credits exhausted")
    elif err.kind == "auth":
        _update_state(db, paused_until=utcnow() + timedelta(hours=1), pause_reason="X rejected the bearer token")
    raise DiscoveryStopped(str(err))


# --- accounts ---------------------------------------------------------------------------------

def _rights_policy(username: str) -> dict:
    return {"store_excerpt": True, "max_excerpt_chars": 280,
            "allow_model_input": settings.x_discovery_allow_model_input, "commercial_use": False,
            "retention_days": settings.x_discovery_retention_days,
            "attribution": f"Source: @{username} on X", "license": "X Developer Agreement"}


def clean_username(raw: str) -> str:
    name = (raw or "").strip().removeprefix("@").strip()
    if not USERNAME.match(name):
        raise ValidationFailed("An X username is 1-15 letters, numbers or underscores.", code="X_USERNAME_INVALID")
    return name


def create_account(db: Session, *, username: str, tier: int = 3, sport_id: uuid.UUID | None = None,
                   notes: str | None = None, actor_id: uuid.UUID | None = None) -> XAccount:
    name = clean_username(username)
    if db.scalar(select(XAccount.id).where(XAccount.username_key == name.lower())):
        raise Conflict(f"@{name} is already monitored.", code="X_ACCOUNT_EXISTS")
    src = Source(name=f"X · @{name}", kind=SourceKind.x, endpoint=f"https://x.com/{name}", sport_id=sport_id,
                 tier=tier, poll_seconds=settings.x_discovery_interval_minutes * 60, enabled=False,
                 rights_policy=_rights_policy(name), allowed_hosts=["x.com"])
    db.add(src)
    db.flush()
    acct = XAccount(username=name, username_key=name.lower(), source_id=src.id, notes=notes, created_by=actor_id)
    db.add(acct)
    db.flush()
    audit(db, actor_id=actor_id, action="x_account.created", entity_type="x_account", entity_id=acct.id,
          summary={"username": name, "tier": tier})
    return acct


def update_account(db: Session, acct: XAccount, changes: dict[str, Any], actor_id: uuid.UUID) -> XAccount:
    src = db.get(Source, acct.source_id)
    if "username" in changes and changes["username"] is not None:
        name = clean_username(changes["username"])
        if name.lower() != acct.username_key:
            if db.scalar(select(XAccount.id).where(XAccount.username_key == name.lower())):
                raise Conflict(f"@{name} is already monitored.", code="X_ACCOUNT_EXISTS")
            # a different account: it has to be verified again, and starts from scratch
            acct.username, acct.username_key = name, name.lower()
            acct.x_user_id = acct.display_name = acct.verified_type = acct.verified_at = None
            acct.status, acct.enabled, acct.since_id, acct.protected = "pending", False, None, False
            src.name, src.endpoint, src.rights_policy = f"X · @{name}", f"https://x.com/{name}", _rights_policy(name)
        else:
            acct.username = name
    if changes.get("enabled") is True and not (acct.status == "verified" and not acct.protected):
        raise Conflict(f"@{acct.username} can't be enabled until it is verified on X (status: {acct.status}).",
                       code="X_ACCOUNT_NOT_VERIFIED")
    if "enabled" in changes and changes["enabled"] is not None:
        acct.enabled = bool(changes["enabled"])
    if changes.get("tier") is not None:
        src.tier = changes["tier"]
    if "sport_id" in changes:
        src.sport_id = changes["sport_id"]
    if "notes" in changes:
        acct.notes = changes["notes"]
    src.enabled = acct.enabled
    acct.version += 1
    src.version += 1
    audit(db, actor_id=actor_id, action="x_account.updated", entity_type="x_account", entity_id=acct.id,
          summary={"changed": sorted(changes), "enabled": acct.enabled})
    return acct


def delete_account(db: Session, acct: XAccount, actor_id: uuid.UUID) -> None:
    """Stop monitoring. Posts already found (and the stories they're in) are kept."""
    src = db.get(Source, acct.source_id)
    src.enabled = False
    src.version += 1
    audit(db, actor_id=actor_id, action="x_account.deleted", entity_type="x_account", entity_id=acct.id,
          summary={"username": acct.username})
    db.delete(acct)


def seed_default_accounts(db: Session, actor_id: uuid.UUID | None = None) -> list[str]:
    """Add the starter accounts (disabled, waiting for verification). Existing ones are skipped."""
    added = []
    for name in DEFAULT_ACCOUNTS:
        if not db.scalar(select(XAccount.id).where(XAccount.username_key == name.lower())):
            create_account(db, username=name, actor_id=actor_id)
            added.append(name)
    return added


def _verification_outcome(err: dict) -> str:
    text = f"{err.get('title', '')} {err.get('detail', '')}".lower()
    if "suspend" in text:
        return "suspended"
    if "not found" in text or "could not find" in text:
        return "not_found"
    return "error"


def verify_accounts(db: Session, accounts: list[XAccount], *, actor_id: uuid.UUID | None) -> list[dict]:
    """Ask X whether each account exists and is public; only then can it be enabled.

    An account that fails (renamed, suspended, protected) is disabled."""
    tok = token(db)
    if not tok:
        raise Conflict("Set X_BEARER_TOKEN to verify X accounts.", code="X_TOKEN_MISSING")
    if _paused_until(db):
        raise Conflict(f"X discovery is paused until {_paused_until(db):%H:%M} UTC "
                       f"({_state(db).get('pause_reason')}).", code="X_PAUSED")
    results = []
    for i in range(0, len(accounts), 100):
        batch = accounts[i:i + 100]
        if _budget_left(db) < len(batch) * settings.x_cost_per_user_read_usd:
            raise Conflict("Today's X API budget is used up.", code="X_BUDGET_REACHED")
        try:
            res = x_api.lookup_users([a.username for a in batch], tok)
        except x_api.XApiError as e:
            _record(db, endpoint="users/by", trigger="verify", account_id=None, actor_id=actor_id, res=None, err=e)
            if e.kind in ("rate_limited", "credits", "auth"):
                try:
                    _stop_for(db, e)
                except DiscoveryStopped:
                    pass
            db.commit()  # keep the call log and pause even though the request fails
            raise AppError(str(e), code="X_API_ERROR", status_code=502) from e
        found = {u["username"].lower(): u for u in (res.data or [])}
        _record(db, endpoint="users/by", trigger="verify", account_id=None, actor_id=actor_id, res=res,
                users=len(found))
        errors = {str(e.get("value", "")).lower(): e for e in res.errors}
        now = utcnow()
        for acct in batch:
            u = found.get(acct.username_key)
            acct.verified_at = now
            if u:
                acct.username, acct.x_user_id = u["username"], str(u["id"])
                acct.display_name, acct.protected = u.get("name"), bool(u.get("protected"))
                acct.verified_type = u.get("verified_type") or ("blue" if u.get("verified") else "none")
                acct.status = "protected" if acct.protected else "verified"
                acct.verification_error = "Protected account: its posts can't be collected." if acct.protected \
                    else None
            else:
                err = errors.get(acct.username_key, {})
                acct.status = _verification_outcome(err) if err else "not_found"
                acct.verification_error = str(err.get("detail") or "X did not return this account.")[:300]
            if acct.status != "verified" and acct.enabled:
                acct.enabled = False
                db.get(Source, acct.source_id).enabled = False
            acct.version += 1
            results.append({"id": acct.id, "username": acct.username, "status": acct.status,
                            "display_name": acct.display_name, "verified_type": acct.verified_type,
                            "error": acct.verification_error})
    audit(db, actor_id=actor_id, action="x_account.verified", entity_type="x_account", entity_id=None,
          summary={"results": {r["username"]: r["status"] for r in results}})
    return results


# --- collection ---------------------------------------------------------------------------------

def _clean_text(text: str) -> str:
    return " ".join(_LINK.sub("", text or "").split())


def _media(tweet: dict, media_by_key: dict[str, dict]) -> list[dict]:
    keys = (tweet.get("attachments") or {}).get("media_keys") or []
    out = []
    for k in keys:
        m = media_by_key.get(k)
        if m:
            out.append({f: m.get(f) for f in ("media_key", "type", "url", "preview_image_url", "width", "height",
                                              "duration_ms") if m.get(f) is not None})
    return out


def _metrics(tweet: dict) -> dict:
    pm = tweet.get("public_metrics") or {}
    return {"like_count": pm.get("like_count", 0), "repost_count": pm.get("retweet_count", 0),
            "reply_count": pm.get("reply_count", 0), "quote_count": pm.get("quote_count", 0),
            "bookmark_count": pm.get("bookmark_count", 0), "impression_count": pm.get("impression_count", 0)}


def _store(db: Session, acct: XAccount, src: Source, tweet: dict, users: dict[str, dict],
           media_by_key: dict[str, dict]) -> tuple[XPost | None, uuid.UUID | None]:
    """Save one post and hand it to the pipeline. Returns (post or None if seen before, story id)."""
    from app.services.ingestion import ingest_raw

    pid = str(tweet["id"])
    if db.scalar(select(XPost.id).where(XPost.post_id == pid)):
        return None, None
    author = users.get(str(tweet.get("author_id")), {})
    username = author.get("username") or acct.username
    published = x_api_dt(tweet.get("created_at"))
    media, metrics = _media(tweet, media_by_key), _metrics(tweet)
    now = utcnow()
    post = XPost(post_id=pid, account_id=acct.id, author_id=str(tweet.get("author_id") or acct.x_user_id or ""),
                 author_name=author.get("name") or acct.display_name, author_username=username,
                 text=tweet.get("text") or "", url=f"https://x.com/{username}/status/{pid}", lang=tweet.get("lang"),
                 media=media, has_media=bool(media), metrics=metrics, like_count=int(metrics["like_count"] or 0),
                 published_at=published, discovered_at=now,
                 retention_until=now + timedelta(days=settings.x_discovery_retention_days))
    db.add(post)
    db.flush()
    text = _clean_text(post.text or "")
    if not text:  # media-only post: nothing factual to work from
        return post, None
    item, story = ingest_raw(db, src, RawItem(
        headline=text[:280], external_id=f"x:{pid}", url=post.url, excerpt=text, published_at=published,
        language=(post.lang or "en")[:8], metadata={"platform": "x", "post_id": pid, "username": username}))
    if item is None:
        return post, None
    post.source_item_id = item.id
    return post, story.id


def x_api_dt(v: str | None) -> datetime | None:
    if not v:
        return None
    try:
        return datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None


def _wants_verification(db: Session, story_id: uuid.UUID, src: Source) -> bool:
    """Extract and check facts once there's something to check them against: an authoritative
    source, claims already on the story, or a second independent source in it."""
    if src.tier <= 2 or db.scalar(select(Claim.id).where(Claim.story_id == story_id).limit(1)):
        return True
    n = db.scalar(select(func.count(func.distinct(SourceItem.source_id)))
                  .join(StoryItem, StoryItem.item_id == SourceItem.id).where(StoryItem.story_id == story_id))
    return (n or 0) >= 2


def _collect(db: Session, acct: XAccount, tok: str, *, trigger: str, actor_id: uuid.UUID | None,
             job_id: uuid.UUID | None) -> dict:
    from app.workers.registry import emit

    src = db.get(Source, acct.source_id)
    run = IngestRun(source_id=src.id, job_id=job_id, trace_id=trace_id_var.get(), items_new=0, items_duplicate=0,
                    state="running")
    db.add(run)
    query = f"from:{acct.username} -is:retweet -is:reply"
    start = None if acct.since_id else utcnow() - timedelta(hours=settings.x_discovery_first_lookback_hours)
    next_token, newest, complete, note = None, None, True, None
    touched: set[uuid.UUID] = set()
    for page in range(settings.x_discovery_max_pages):
        worst_case = settings.x_discovery_max_results * settings.x_cost_per_post_read_usd
        if _budget_left(db) < worst_case:
            complete, note = page > 0 and next_token is None, "daily budget reached"
            break
        try:
            res = x_api.search_recent(query, tok, max_results=settings.x_discovery_max_results,
                                      since_id=acct.since_id, start_time=start, next_token=next_token)
        except x_api.XApiError as e:
            _record(db, endpoint="tweets/search/recent", trigger=trigger, account_id=acct.id, actor_id=actor_id,
                    res=None, err=e)
            acct.last_error = src.last_error = str(e)[:300]
            run.state, run.ended_at, run.safe_error = "failed", utcnow(), str(e)[:300]
            if e.kind in ("rate_limited", "credits", "auth"):
                _stop_for(db, e)
            return {"username": acct.username, "error": str(e)}
        tweets = res.data or []
        _record(db, endpoint="tweets/search/recent", trigger=trigger, account_id=acct.id, actor_id=actor_id,
                res=res, posts=len(tweets))
        users = {str(u["id"]): u for u in res.includes.get("users", [])}
        media = {m["media_key"]: m for m in res.includes.get("media", []) if m.get("media_key")}
        if page == 0:
            newest = res.meta.get("newest_id")
        for t in tweets:
            post, story_id = _store(db, acct, src, t, users, media)
            if post is None:
                run.items_duplicate += 1
                continue
            run.items_new += 1
            if story_id:
                touched.add(story_id)
        next_token = res.meta.get("next_token")
        if not next_token:
            break
    else:
        note = "more posts than the page limit: older ones were skipped"
    now = utcnow()
    if complete:  # only then is it safe to ask for "newer than this" next time
        acct.since_id = newest or acct.since_id
    acct.last_polled_at = src.last_synced_at = now
    acct.last_error = src.last_error = None if complete else note
    src.cursor = acct.since_id
    run.state, run.ended_at = ("succeeded" if complete else "partial"), now
    db.flush()  # new story links must be visible to the corroboration check
    for sid in touched:
        if _wants_verification(db, sid, src):
            emit(db, "story.verify", {"story_id": sid})
    return {"username": acct.username, "new": run.items_new, "duplicates": run.items_duplicate,
            "stories": sorted(str(s) for s in touched), **({"note": note} if note else {})}


def discover(db: Session, *, trigger: str, account_ids: list[uuid.UUID] | None = None,
             actor_id: uuid.UUID | None = None, job_id: uuid.UUID | None = None,
             include_disabled: bool = False) -> dict:
    """Collect new posts from enabled, verified accounts (or the given ones). Never publishes.

    ``include_disabled``: a person asked for these accounts by name ("Sync now"), so verified
    accounts are collected even if not enabled for automated polling."""
    tok = token(db)
    if not tok:
        return {"skipped": "X_BEARER_TOKEN is not set"}
    paused = _paused_until(db)
    if paused:
        return {"skipped": f"paused until {paused.isoformat()} ({_state(db).get('pause_reason')})"}
    q = select(XAccount).where(XAccount.status == "verified").order_by(
        XAccount.last_polled_at.asc().nullsfirst(), XAccount.username_key)
    if account_ids:
        q = q.where(XAccount.id.in_(account_ids))
    if not (account_ids and include_disabled):
        q = q.where(XAccount.enabled.is_(True))
    accounts = list(db.scalars(q))
    results, stopped = [], None
    for acct in accounts:
        try:
            results.append(_collect(db, acct, tok, trigger=trigger, actor_id=actor_id, job_id=job_id))
        except DiscoveryStopped as e:
            stopped = str(e)
            results.append({"username": acct.username, "error": stopped})
            db.commit()
            break
        db.commit()  # each account's posts, cursor and call log are kept even if a later one fails
    return {"accounts": len(accounts), "new_posts": sum(r.get("new", 0) for r in results),
            "results": results, **({"stopped": stopped} if stopped else {}),
            "spent_today_usd": round(spent_since(db, _day_start()), 4)}


def periodic_tick(db: Session) -> dict:
    """Beat calls this every minute; it runs discovery when the switch is on and the interval is up."""
    state = monitoring_state(db)
    if not state["enabled"]:
        return {"skipped": "automated monitoring is off"}
    last = state["last_scheduled_run_at"]
    if last and last + timedelta(minutes=state["interval_minutes"]) > utcnow():
        return {"skipped": "not due"}
    _update_state(db, last_scheduled_run_at=utcnow())
    return discover(db, trigger="schedule")


# --- reporting and retention ----------------------------------------------------------------------

def _usage_since(db: Session, since: datetime) -> dict:
    row = db.execute(select(func.count(XApiCall.id), func.coalesce(func.sum(XApiCall.posts_read), 0),
                            func.coalesce(func.sum(XApiCall.users_read), 0),
                            func.coalesce(func.sum(XApiCall.estimated_cost_usd), 0.0))
                     .where(XApiCall.created_at >= since)).one()
    errors = db.scalar(select(func.count(XApiCall.id)).where(XApiCall.created_at >= since,
                                                             XApiCall.ok.is_(False))) or 0
    return {"requests": int(row[0]), "posts_read": int(row[1]), "users_read": int(row[2]),
            "estimated_cost_usd": round(float(row[3]), 4), "errors": int(errors)}


def usage_by_day(db: Session, days: int) -> list[dict]:
    start = _day_start() - timedelta(days=days - 1)
    calls = db.scalars(select(XApiCall).where(XApiCall.created_at >= start)).all()
    out: dict[str, dict] = {}
    for d in range(days):
        key = (start + timedelta(days=d)).date().isoformat()
        out[key] = {"date": key, "requests": 0, "posts_read": 0, "users_read": 0, "estimated_cost_usd": 0.0,
                    "errors": 0}
    for c in calls:
        row = out.get(c.created_at.astimezone(UTC).date().isoformat())
        if row:
            row["requests"] += 1
            row["posts_read"] += c.posts_read
            row["users_read"] += c.users_read
            row["estimated_cost_usd"] = round(row["estimated_cost_usd"] + c.estimated_cost_usd, 6)
            row["errors"] += 0 if c.ok else 1
    return list(out.values())


def status(db: Session) -> dict:
    today = _usage_since(db, _day_start())
    accounts = db.scalars(select(XAccount)).all()
    last_call = db.scalar(select(XApiCall).order_by(XApiCall.created_at.desc()).limit(1))
    recent_errors = db.scalars(select(XApiCall).where(XApiCall.ok.is_(False))
                               .order_by(XApiCall.created_at.desc()).limit(5)).all()
    return {
        "token_configured": bool(token(db)),
        "monitoring": monitoring_state(db),
        "accounts": {"total": len(accounts), "enabled": sum(a.enabled for a in accounts),
                     "verified": sum(a.status == "verified" for a in accounts),
                     "pending": sum(a.status == "pending" for a in accounts),
                     "failing": sum(a.status not in ("verified", "pending") for a in accounts)},
        "budget": {"daily_usd": settings.x_discovery_daily_budget_usd,
                   "spent_today_usd": today["estimated_cost_usd"],
                   "remaining_today_usd": round(max(0.0, settings.x_discovery_daily_budget_usd
                                                    - today["estimated_cost_usd"]), 4),
                   "resets_at": _day_start() + timedelta(days=1),
                   "cost_per_post_read_usd": settings.x_cost_per_post_read_usd,
                   "cost_per_user_read_usd": settings.x_cost_per_user_read_usd},
        "usage": {"today": today, "last_30_days": _usage_since(db, _day_start() - timedelta(days=29))},
        "rate_limit": {"remaining": last_call.rate_limit_remaining if last_call else None,
                       "reset_at": last_call.rate_limit_reset_at if last_call else None,
                       "last_call_at": last_call.created_at if last_call else None},
        "recent_errors": [{"at": c.created_at, "endpoint": c.endpoint, "status": c.status_code, "error": c.error}
                          for c in recent_errors],
        "posts": {"total": db.scalar(select(func.count(XPost.id))) or 0,
                  "today": db.scalar(select(func.count(XPost.id)).where(XPost.created_at >= _day_start())) or 0},
    }


def purge_expired_posts(db: Session) -> int:
    """Clear post text and media references after the retention period (ids and links stay)."""
    n = 0
    for p in db.scalars(select(XPost).where(XPost.retention_until.isnot(None), XPost.retention_until <= utcnow(),
                                            XPost.purged.is_(False))):
        p.text, p.media, p.has_media, p.purged = None, [], False, True
        n += 1
    return n


def get_account(db: Session, account_id: uuid.UUID) -> XAccount:
    acct = db.get(XAccount, account_id)
    if not acct:
        raise NotFound("X account not found.")
    return acct
