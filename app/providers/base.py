"""Social provider adapter contract: validate, publish, reconcile, fetch_metrics, revoke (+ OAuth)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import httpx

ERROR_TRANSIENT = "transient"  # safe to retry later (nothing was created)
ERROR_PERMANENT = "permanent"  # needs a content/config fix
ERROR_AUTH = "auth"  # token revoked/expired/insufficient scope: stop the account
ERROR_UNKNOWN = "unknown"  # request may have been accepted: reconcile, never blindly repost


class ProviderError(Exception):
    def __init__(self, kind: str, code: str, message: str, *, retry_after: float | None = None,
                 http_status: int | None = None, provider_request_id: str | None = None):
        super().__init__(message)
        self.kind, self.code, self.message = kind, code, message
        self.retry_after, self.http_status, self.provider_request_id = retry_after, http_status, provider_request_id


@dataclass
class MediaRef:
    url: str  # short-lived signed HTTPS URL
    mime: str
    alt_text: str | None
    load_bytes: Callable[[], bytes]


@dataclass
class AccountCreds:
    external_account_id: str
    access_token: str | None
    refresh_token: str | None = None


@dataclass
class PublishRequest:
    caption: str
    media: list[MediaRef]
    idempotency_key: str
    reply_to_remote_id: str | None = None


@dataclass
class PublishResult:
    remote_post_id: str
    remote_url: str | None = None
    provider_request_id: str | None = None
    container_id: str | None = None
    media_ids: list[str] = field(default_factory=list)


@dataclass
class ReconcileResult:
    found: bool | None  # True: post exists; False: confirmed absent; None: cannot tell
    remote_post_id: str | None = None
    remote_url: str | None = None
    evidence: str | None = None


@dataclass
class ConnectedIdentity:
    external_id: str
    display_name: str
    access_token: str
    refresh_token: str | None = None
    expires_in: int | None = None
    scopes: list[str] = field(default_factory=list)
    profile: dict = field(default_factory=dict)


@dataclass
class TokenRefresh:
    access_token: str
    refresh_token: str | None
    expires_in: int | None


@dataclass
class Identity:
    """Who a token belongs to, as the provider reports it (read-only check)."""

    external_id: str
    display_name: str
    profile: dict = field(default_factory=dict)  # name, username, avatar_url, verified


ProgressFn = Callable[..., None]  # on_progress(container_id=..., media_ids=[...], provider_request_id=...)


class ProviderAdapter:
    platform: str = "base"
    scopes: list[str] = []
    supports_pkce = False
    supports_revoke = False
    supports_refresh = False

    @property
    def configured(self) -> bool:
        """False when the app credentials needed to start OAuth are missing."""
        return True

    # --- OAuth ----------------------------------------------------------------
    def authorize_url(self, *, state: str, redirect_uri: str, code_challenge: str | None) -> str:
        raise NotImplementedError

    def exchange_code(self, *, code: str, redirect_uri: str, code_verifier: str | None) -> list[ConnectedIdentity]:
        raise NotImplementedError

    def refresh(self, creds: AccountCreds) -> TokenRefresh:
        raise ProviderError(ERROR_AUTH, "REFRESH_UNSUPPORTED", "reconnect the account")

    def revoke(self, creds: AccountCreds) -> bool:
        return False

    def whoami(self, creds: AccountCreds) -> Identity | None:
        """Read-only token check. None: the provider has no such check."""
        return None

    # --- publishing -------------------------------------------------------------
    def validate(self, caption: str, media: list[MediaRef]) -> list[str]:
        return []

    def publish(self, creds: AccountCreds, req: PublishRequest, on_progress: ProgressFn) -> PublishResult:
        raise NotImplementedError

    def reconcile(self, creds: AccountCreds, *, caption: str, since: datetime,
                  container_id: str | None = None) -> ReconcileResult:
        return ReconcileResult(found=None)

    def fetch_metrics(self, creds: AccountCreds, remote_post_id: str) -> dict[str, float | None]:
        return {}


def _retry_after(resp: httpx.Response) -> float | None:
    ra = resp.headers.get("retry-after") or resp.headers.get("x-rate-limit-reset")
    if not ra:
        return None
    try:
        v = float(ra)
    except ValueError:
        return None
    if v > 1e9:  # epoch reset timestamp (X)
        v = max(0.0, v - datetime.now().timestamp())
    return v


def _detail(resp: httpx.Response) -> str:
    """The provider's own short explanation (OAuth error, X problem, Graph error); never tokens."""
    try:
        body = resp.json()
    except ValueError:
        return ""
    if not isinstance(body, dict):
        return ""
    err = body.get("error")
    if isinstance(err, dict):  # Meta Graph
        parts = [err.get("type"), err.get("message")]
    elif isinstance(err, str):  # OAuth 2.0 token endpoint
        parts = [err, body.get("error_description")]
    else:  # X API v2 problem details
        errs = body.get("errors")
        first = errs[0] if isinstance(errs, list) and errs and isinstance(errs[0], dict) else {}
        parts = [body.get("title"), body.get("detail") or first.get("message")]
    return ": ".join(str(p) for p in parts if p)[:300]


Classifier = Callable[[httpx.Response, bool, "str | None"], "ProviderError | None"]


def http_call(client: httpx.Client, method: str, url: str, *, final: bool,
              classify: Classifier | None = None, **kw: Any) -> httpx.Response:
    """Map transport/HTTP failures to provider error kinds.

    ``final`` marks the request that creates the public post: any ambiguity there is UNKNOWN.
    ``classify(resp, final, request_id)`` lets an adapter map its own error bodies (e.g. Meta Graph
    error codes, which arrive as HTTP 400) before the generic status-code mapping applies.
    """
    try:
        resp = client.request(method, url, **kw)
    except (httpx.ConnectError, httpx.ConnectTimeout) as e:
        raise ProviderError(ERROR_TRANSIENT, "CONNECT_FAILED", "provider unreachable") from e
    except (httpx.ReadTimeout, httpx.WriteTimeout, httpx.RemoteProtocolError, httpx.ReadError) as e:
        if final:
            raise ProviderError(ERROR_UNKNOWN, "TIMEOUT_AFTER_SEND", "no response after sending; reconcile") from e
        raise ProviderError(ERROR_TRANSIENT, "TIMEOUT", "provider timed out") from e
    req_id = resp.headers.get("x-request-id") or resp.headers.get("x-fb-trace-id") or \
        resp.headers.get("x-transaction-id")
    if resp.status_code < 400:
        return resp
    if classify is not None:
        mapped = classify(resp, final, req_id)
        if mapped is not None:
            raise mapped
    code = f"HTTP_{resp.status_code}"
    detail = _detail(resp) if resp.status_code < 500 else ""

    def msg(text: str) -> str:
        return f"{text} ({detail})" if detail else text

    if resp.status_code == 429:
        raise ProviderError(ERROR_TRANSIENT, "RATE_LIMITED", msg("provider rate limit"), retry_after=_retry_after(resp),
                            http_status=429, provider_request_id=req_id)
    if resp.status_code == 401:
        raise ProviderError(ERROR_AUTH, "UNAUTHORIZED", msg("token rejected"), http_status=401,
                            provider_request_id=req_id)
    if resp.status_code == 403:
        raise ProviderError(ERROR_AUTH if not final else ERROR_PERMANENT, "FORBIDDEN",
                            msg("permission denied or content refused"), http_status=403, provider_request_id=req_id)
    if resp.status_code >= 500:
        if final and resp.status_code != 503:
            raise ProviderError(ERROR_UNKNOWN, code, "provider error after sending; reconcile",
                                http_status=resp.status_code, provider_request_id=req_id)
        raise ProviderError(ERROR_TRANSIENT, code, "provider unavailable", retry_after=_retry_after(resp),
                            http_status=resp.status_code, provider_request_id=req_id)
    raise ProviderError(ERROR_PERMANENT, code, msg("provider rejected the request"), http_status=resp.status_code,
                        provider_request_id=req_id)
