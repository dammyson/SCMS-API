"""Read-only X API v2 client for discovery: user lookup and recent search, with an app bearer token.

Nothing here posts or touches the publishing integration. Responses are untrusted data. The token
is sent only to the configured X API host and never appears in errors or logs.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.config import settings

ALLOWED_HOSTS = {"api.x.com", "api.twitter.com"}

TWEET_FIELDS = "created_at,author_id,public_metrics,attachments,lang,entities"
EXPANSIONS = "author_id,attachments.media_keys"
USER_FIELDS = "name,username,verified,verified_type,protected"
MEDIA_FIELDS = "type,url,preview_image_url,width,height,duration_ms"


class XApiError(Exception):
    """A failed X API call. ``kind``: auth | rate_limited | credits | bad_request | transient."""

    def __init__(self, message: str, *, kind: str, status: int | None = None,
                 reset_at: datetime | None = None, response: XResponse | None = None):
        super().__init__(message)
        self.kind, self.status, self.reset_at, self.response = kind, status, reset_at, response


@dataclass
class XResponse:
    status: int
    data: Any
    includes: dict[str, Any] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)
    errors: list[dict[str, Any]] = field(default_factory=list)
    rate_remaining: int | None = None
    rate_reset_at: datetime | None = None


def _client() -> httpx.Client:
    """Separate so tests can swap in a fake transport."""
    return httpx.Client(timeout=settings.ingest_timeout_seconds, follow_redirects=False,
                        headers={"User-Agent": "sportflux-discovery/1.0"})


def _int(v: str | None) -> int | None:
    try:
        return int(v) if v is not None else None
    except ValueError:
        return None


def _reset(headers: httpx.Headers) -> datetime | None:
    ts = _int(headers.get("x-rate-limit-reset"))
    return datetime.fromtimestamp(ts, UTC) if ts else None


def _message(body: Any, status: int) -> str:
    if isinstance(body, dict):
        for key in ("detail", "title"):
            if isinstance(body.get(key), str):
                return body[key][:300]
        errs = body.get("errors")
        if isinstance(errs, list) and errs and isinstance(errs[0], dict):
            return str(errs[0].get("message") or errs[0].get("detail") or "")[:300]
    return f"HTTP {status}"


def get(path: str, params: dict[str, Any], token: str) -> XResponse:
    base = settings.x_api_base.rstrip("/")
    if urlsplit(base).hostname not in ALLOWED_HOSTS or not base.startswith("https://"):
        raise XApiError("X_API_BASE must be https://api.x.com", kind="bad_request")
    with _client() as client:
        try:
            r = client.get(f"{base}/2/{path}", params=params, headers={"Authorization": f"Bearer {token}"})
        except httpx.TimeoutException as e:
            raise XApiError("X API timed out", kind="transient") from e
        except httpx.HTTPError as e:
            raise XApiError(f"X API unreachable ({type(e).__name__})", kind="transient") from e
    try:
        body = r.json()
    except ValueError:
        body = None
    out = XResponse(status=r.status_code, data=(body or {}).get("data") if isinstance(body, dict) else None,
                    includes=(body or {}).get("includes") or {} if isinstance(body, dict) else {},
                    meta=(body or {}).get("meta") or {} if isinstance(body, dict) else {},
                    errors=(body or {}).get("errors") or [] if isinstance(body, dict) else [],
                    rate_remaining=_int(r.headers.get("x-rate-limit-remaining")), rate_reset_at=_reset(r.headers))
    if r.status_code == 200:
        return out
    msg = _message(body, r.status_code)
    if r.status_code == 429:
        raise XApiError(f"Rate limited by X: {msg}", kind="rate_limited", status=429,
                        reset_at=out.rate_reset_at, response=out)
    if r.status_code == 402:
        raise XApiError(f"X API credits exhausted: {msg}", kind="credits", status=402, response=out)
    if r.status_code in (401, 403):
        raise XApiError(f"X rejected the bearer token: {msg}", kind="auth", status=r.status_code, response=out)
    if r.status_code >= 500:
        raise XApiError(f"X API error: {msg}", kind="transient", status=r.status_code, response=out)
    raise XApiError(f"X refused the request: {msg}", kind="bad_request", status=r.status_code, response=out)


def lookup_users(usernames: list[str], token: str) -> XResponse:
    """GET /2/users/by (up to 100 usernames). Unknown/suspended names come back in ``errors``."""
    return get("users/by", {"usernames": ",".join(usernames), "user.fields": USER_FIELDS}, token)


def search_recent(query: str, token: str, *, max_results: int, since_id: str | None = None,
                  start_time: datetime | None = None, next_token: str | None = None) -> XResponse:
    """GET /2/tweets/search/recent, newest first."""
    params: dict[str, Any] = {"query": query, "max_results": max_results, "tweet.fields": TWEET_FIELDS,
                              "expansions": EXPANSIONS, "user.fields": USER_FIELDS, "media.fields": MEDIA_FIELDS}
    if since_id:
        params["since_id"] = since_id
    elif start_time:
        params["start_time"] = start_time.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    if next_token:
        params["next_token"] = next_token
    return get("tweets/search/recent", params, token)
