"""Meta adapters: Facebook Pages and Instagram (professional accounts) via the Graph API.

Two kinds of Instagram credentials exist, on different hosts:

* Instagram API with **Facebook Login** (tokens start ``EAA``): ``graph.facebook.com`` with the
  Instagram professional account id that is linked to a Facebook Page.
* Instagram API with **Instagram Login** (tokens start ``IG``): ``graph.instagram.com``.

``InstagramAdapter`` picks the host from the token unless ``INSTAGRAM_GRAPH_HOST`` pins it.
Publishing follows Meta's content publishing flow: ``POST /{ig-user-id}/media`` (container) →
``GET /{container-id}?fields=status_code`` until ``FINISHED`` → ``POST /{ig-user-id}/media_publish``.
Facebook posts go to ``POST /{page-id}/feed`` (text) or ``POST /{page-id}/photos`` (one image).

Tokens are sent in the Authorization header, never in URLs, and never appear in errors.
Meta returns most errors as HTTP 400 with a Graph error code; ``graph_error`` maps those codes
(expired token, missing permission, rate limit, duplicate post, media problems) to the provider
error kinds the publishing pipeline already understands.
"""

from __future__ import annotations

import ipaddress
import json
import re
import time
from datetime import datetime
from urllib.parse import urlencode, urlsplit

import httpx

from app.providers.base import (
    ERROR_AUTH,
    ERROR_PERMANENT,
    ERROR_TRANSIENT,
    ERROR_UNKNOWN,
    ConnectedIdentity,
    Identity,
    ProviderAdapter,
    ProviderError,
    PublishResult,
    ReconcileResult,
    TokenRefresh,
    http_call,
)

FACEBOOK_CAPTION_MAX = 63206
INSTAGRAM_CAPTION_MAX = 2200

# Graph API error codes (developers.facebook.com/docs/graph-api/guides/error-handling,
# /docs/instagram-platform/instagram-graph-api/reference/error-codes).
_AUTH_CODES = {102, 190}
_AUTH_SUBCODES = {458, 459, 460, 463, 464, 467, 492}
_RATE_CODES = {4, 17, 32, 613}
_IG_RATE_SUBCODES = {2207042}  # content publishing limit reached
_IG_TRANSIENT_SUBCODES = {2207001, 2207003}  # server error / timeout fetching the media
_TOKEN_LIKE = re.compile(r"\b(EAA|IG[A-Z]{2})[A-Za-z0-9_-]{20,}")

_sleep = time.sleep  # patched in tests


def _client(timeout: float = 30.0) -> httpx.Client:
    return httpx.Client(timeout=httpx.Timeout(timeout, connect=10.0))


def _auth(token: str | None) -> dict[str, str]:
    return {"Authorization": f"Bearer {token or ''}"}


def _norm(s: str) -> str:
    return " ".join((s or "").split())[:300]


def scrub(text: str) -> str:
    """Remove anything token-shaped from a provider message before it is stored or shown."""
    return _TOKEN_LIKE.sub("[redacted]", text or "")[:300]


def is_public_https(url: str) -> bool:
    """True when Meta's servers could fetch ``url``: HTTPS on a public host."""
    parts = urlsplit(url or "")
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not host or host == "localhost" or host.endswith((".localhost", ".local",
                                                                                    ".internal")):
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True
    return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_unspecified)


def _usage_wait(resp: httpx.Response) -> float | None:
    """Seconds until Meta lifts a business-use-case throttle (header reports minutes)."""
    raw = resp.headers.get("x-business-use-case-usage")
    if not raw:
        return None
    try:
        usage = json.loads(raw)
        mins = [int(u.get("estimated_time_to_regain_access") or 0) for v in usage.values() for u in v]
    except (ValueError, AttributeError, TypeError):
        return None
    return max(mins) * 60.0 if mins and max(mins) > 0 else None


def graph_error(resp: httpx.Response, final: bool, request_id: str | None) -> ProviderError | None:
    """Map a Graph API error body to a ProviderError; None lets the generic HTTP mapping decide."""
    try:
        body = resp.json()
    except ValueError:
        return None
    err = body.get("error") if isinstance(body, dict) else None
    if not isinstance(err, dict) or err.get("code") is None:
        return None
    try:
        code, sub = int(err.get("code") or 0), int(err.get("error_subcode") or 0)
    except (TypeError, ValueError):
        return None
    detail = scrub(str(err.get("error_user_msg") or err.get("message") or ""))
    kw = {"http_status": resp.status_code, "provider_request_id": err.get("fbtrace_id") or request_id}

    def e(kind: str, c: str, text: str, **extra) -> ProviderError:
        return ProviderError(kind, c, f"{text} (Meta {code}{'/' + str(sub) if sub else ''}: {detail})"
                             if detail else text, **kw, **extra)

    if code in _AUTH_CODES or sub in _AUTH_SUBCODES:
        expired = sub == 463 or "expired" in detail.lower()
        return e(ERROR_AUTH, "TOKEN_EXPIRED" if expired else "TOKEN_INVALID",
                 "Meta access token has expired" if expired else "Meta rejected the access token")
    if code == 10 or 200 <= code < 300:
        return e(ERROR_AUTH, "PERMISSION_DENIED", "The token is missing a permission this action needs")
    if code in _RATE_CODES or 80001 <= code <= 80014 or sub in _IG_RATE_SUBCODES:
        return e(ERROR_TRANSIENT, "RATE_LIMITED", "Meta rate limit reached", retry_after=_usage_wait(resp))
    if code == 506:
        return e(ERROR_PERMANENT, "DUPLICATE_POST", "Meta refused this as a duplicate of a recent post")
    if code == 368:
        return e(ERROR_PERMANENT, "BLOCKED_BY_META", "Meta temporarily blocked this action")
    if code in (1, 2) or sub in _IG_TRANSIENT_SUBCODES or err.get("is_transient"):
        if final:  # the post request reached Meta; whether it was created is unknown
            return e(ERROR_UNKNOWN, "META_ERROR_AFTER_SEND", "Meta reported a temporary error after sending; reconcile")
        return e(ERROR_TRANSIENT, "META_TEMPORARY_ERROR", "Meta is temporarily unavailable")
    if code in (9004, 324, 352) or 36000 <= code <= 36003 or 2207000 <= sub < 2208000:
        return e(ERROR_PERMANENT, "MEDIA_INVALID", "Meta could not use the image")
    if code == 100:
        return e(ERROR_PERMANENT, "INVALID_PARAMETER", "Meta rejected a request parameter")
    return None


def meta_call(client: httpx.Client, method: str, url: str, *, final: bool, retries: int = 0,
              **kw) -> httpx.Response:
    """One Graph request with Meta error mapping and bounded exponential backoff.

    Only requests that cannot create a public post may pass ``retries`` (reads, status checks,
    Instagram container creation). The post-creating request is never retried here: an ambiguous
    outcome becomes UNKNOWN and is resolved by reconciliation.
    """
    attempt = 0
    while True:
        try:
            return http_call(client, method, url, final=final, classify=graph_error, **kw)
        except ProviderError as err:
            if final or err.kind != ERROR_TRANSIENT or attempt >= retries:
                raise
            if err.retry_after is not None and err.retry_after > 10:
                raise  # a long throttle: let the job scheduler wait instead of holding the worker
            _sleep(err.retry_after if err.retry_after is not None else min(8.0, 0.5 * 2 ** attempt))
            attempt += 1


def _ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S%z")
    except ValueError:
        return None


class InstagramAdapter(ProviderAdapter):
    platform = "instagram"
    scopes = ["instagram_business_basic", "instagram_business_content_publishing"]
    supports_refresh = True

    def __init__(self, version: str, app_id: str, app_secret: str | None, poll_seconds: float = 2.0,
                 poll_max: int = 30, host: str = "auto"):
        self.v, self.app_id, self.app_secret = version, app_id, app_secret
        self.graph = f"https://graph.instagram.com/{version}"  # Instagram Login (OAuth connect)
        self.poll_seconds, self.poll_max, self.host = poll_seconds, poll_max, host

    @property
    def configured(self) -> bool:
        return bool(self.app_id and self.app_secret)

    def host_for(self, token: str | None) -> str:
        mode = self.host
        if mode == "auto":
            mode = "instagram" if (token or "").startswith("IG") else "facebook"
        return f"https://graph.{mode}.com/{self.v}"

    # --- OAuth (Instagram Login) ------------------------------------------------------
    def authorize_url(self, *, state, redirect_uri, code_challenge):
        return "https://www.instagram.com/oauth/authorize?" + urlencode({
            "client_id": self.app_id, "redirect_uri": redirect_uri, "response_type": "code",
            "scope": ",".join(self.scopes), "state": state})

    def exchange_code(self, *, code, redirect_uri, code_verifier):
        with _client() as c:
            short = meta_call(c, "POST", "https://api.instagram.com/oauth/access_token", final=False, data={
                "client_id": self.app_id, "client_secret": self.app_secret, "grant_type": "authorization_code",
                "redirect_uri": redirect_uri, "code": code}).json()
            long = meta_call(c, "GET", "https://graph.instagram.com/access_token", final=False, params={
                "grant_type": "ig_exchange_token", "client_secret": self.app_secret},
                headers=_auth(short["access_token"])).json()
            me = meta_call(c, "GET", f"{self.graph}/me", final=False, params={"fields": "user_id,username"},
                           headers=_auth(long["access_token"])).json()
        return [ConnectedIdentity(external_id=str(me.get("user_id") or short.get("user_id")),
                                  display_name="@" + me.get("username", ""), access_token=long["access_token"],
                                  expires_in=long.get("expires_in"), scopes=list(self.scopes))]

    def refresh(self, creds):
        if not (creds.access_token or "").startswith("IG"):
            raise ProviderError(ERROR_AUTH, "REFRESH_UNSUPPORTED", "issue a new token in Meta Business Suite")
        with _client() as c:
            r = meta_call(c, "GET", "https://graph.instagram.com/refresh_access_token", final=False,
                          params={"grant_type": "ig_refresh_token"}, headers=_auth(creds.access_token)).json()
        return TokenRefresh(r["access_token"], None, r.get("expires_in"))

    def whoami(self, creds):
        base, hdr = self.host_for(creds.access_token), _auth(creds.access_token)
        with _client() as c:
            if "graph.instagram.com" in base:
                me = meta_call(c, "GET", f"{base}/me", final=False, retries=2, headers=hdr, params={
                    "fields": "user_id,username,name,profile_picture_url,account_type"}).json()
                ext = str(me.get("user_id") or me.get("id") or "")
            else:
                me = meta_call(c, "GET", f"{base}/{creds.external_account_id}", final=False, retries=2, headers=hdr,
                               params={"fields": "id,username,name,profile_picture_url"}).json()
                ext = str(me.get("id") or "")
        username = me.get("username") or ""
        return Identity(external_id=ext, display_name=f"@{username}" if username else me.get("name", ""),
                        profile={"name": me.get("name"), "username": username,
                                 "avatar_url": me.get("profile_picture_url")})

    # --- publishing -------------------------------------------------------------------
    def validate(self, caption, media):
        issues = []
        if len(media) != 1:
            issues.append("Instagram publishes exactly one image")
        if len(caption) > INSTAGRAM_CAPTION_MAX:
            issues.append(f"caption exceeds {INSTAGRAM_CAPTION_MAX} characters")
        return issues

    def publish(self, creds, req, on_progress):
        if len(req.media) != 1:
            raise ProviderError(ERROR_PERMANENT, "MEDIA_REQUIRED", "Instagram needs exactly one image")
        image = req.media[0]
        if not is_public_https(image.url):
            raise ProviderError(ERROR_PERMANENT, "MEDIA_NOT_PUBLIC",
                                "Instagram downloads the image from its URL, so it must be on public HTTPS "
                                "storage (configure S3/R2 storage; localhost URLs cannot be reached by Meta)")
        if image.mime != "image/jpeg":
            raise ProviderError(ERROR_PERMANENT, "MEDIA_FORMAT", "Instagram image posts must be JPEG")
        base, hdr, ig = self.host_for(creds.access_token), _auth(creds.access_token), creds.external_account_id
        with _client() as c:
            body = {"image_url": image.url, "caption": req.caption}
            if image.alt_text:
                body["alt_text"] = image.alt_text[:1000]
            # An unpublished container is invisible and expires, so creating one is safe to retry.
            ctr = meta_call(c, "POST", f"{base}/{ig}/media", final=False, retries=2, data=body,
                            headers=hdr).json()["id"]
            on_progress(container_id=ctr)
            for _ in range(self.poll_max):
                st = meta_call(c, "GET", f"{base}/{ctr}", final=False, retries=2, headers=hdr,
                               params={"fields": "status_code,status"}).json()
                code = st.get("status_code")
                if code == "FINISHED":
                    break
                if code in ("ERROR", "EXPIRED"):
                    why = scrub(str(st.get("status") or ""))
                    raise ProviderError(ERROR_PERMANENT, f"CONTAINER_{code}",
                                        "Instagram could not process the image" + (f" ({why})" if why else ""))
                if code == "PUBLISHED":
                    raise ProviderError(ERROR_UNKNOWN, "CONTAINER_ALREADY_PUBLISHED",
                                        "container was already published; reconcile")
                _sleep(self.poll_seconds)
            else:
                raise ProviderError(ERROR_TRANSIENT, "CONTAINER_NOT_READY", "Instagram is still processing the image")
            resp = meta_call(c, "POST", f"{base}/{ig}/media_publish", final=True, data={"creation_id": ctr},
                             headers=hdr)
            media_id = resp.json().get("id")
            if not media_id:
                raise ProviderError(ERROR_UNKNOWN, "NO_MEDIA_ID", "publish accepted without id; reconcile")
            link = None
            try:
                link = meta_call(c, "GET", f"{base}/{media_id}", final=False, retries=1, headers=hdr,
                                 params={"fields": "permalink"}).json().get("permalink")
            except ProviderError:
                pass
        return PublishResult(remote_post_id=media_id, remote_url=link, container_id=ctr,
                             provider_request_id=resp.headers.get("x-fb-trace-id"))

    def reconcile(self, creds, *, caption, since, container_id=None):
        base, hdr = self.host_for(creds.access_token), _auth(creds.access_token)
        status = None
        with _client() as c:
            if container_id:
                status = meta_call(c, "GET", f"{base}/{container_id}", final=False, retries=2, headers=hdr,
                                   params={"fields": "status_code"}).json().get("status_code")
                if status in ("ERROR", "EXPIRED", "FINISHED", "IN_PROGRESS"):
                    # The container was never published (FINISHED = ready but unused), so no post exists.
                    return ReconcileResult(False, evidence=f"container {status}, not published")
            r = meta_call(c, "GET", f"{base}/{creds.external_account_id}/media", final=False, retries=2,
                          headers=hdr, params={"fields": "id,caption,timestamp,permalink", "limit": 25}).json()
        for m in r.get("data") or []:
            when = _ts(m.get("timestamp"))
            if _norm(m.get("caption", "")) == _norm(caption) and (when is None or when >= since):
                return ReconcileResult(True, m["id"], m.get("permalink"), "media caption match")
        if status == "PUBLISHED":
            return ReconcileResult(None, evidence="container published but the post is not listed yet")
        return ReconcileResult(False if container_id else None, evidence="no matching media found")

    def fetch_metrics(self, creds, remote_post_id):
        try:
            with _client() as c:
                r = meta_call(c, "GET", f"{self.host_for(creds.access_token)}/{remote_post_id}/insights",
                              final=False, retries=1, headers=_auth(creds.access_token),
                              params={"metric": "reach,likes,comments,shares,saved"}).json()
        except ProviderError:
            return {"reach": None, "likes": None, "comments": None, "shares": None}
        out = {}
        for m in r.get("data") or []:
            vals = m.get("values") or [{}]
            out[m["name"]] = vals[0].get("value")
        return out


class FacebookPageAdapter(ProviderAdapter):
    platform = "facebook"
    scopes = ["pages_show_list", "pages_read_engagement", "pages_manage_posts"]

    def __init__(self, version: str, app_id: str, app_secret: str | None):
        self.v, self.app_id, self.app_secret = version, app_id, app_secret
        self.graph = f"https://graph.facebook.com/{version}"

    @property
    def configured(self) -> bool:
        return bool(self.app_id and self.app_secret)

    def authorize_url(self, *, state, redirect_uri, code_challenge):
        return f"https://www.facebook.com/{self.v}/dialog/oauth?" + urlencode({
            "client_id": self.app_id, "redirect_uri": redirect_uri, "state": state,
            "scope": ",".join(self.scopes), "response_type": "code"})

    def exchange_code(self, *, code, redirect_uri, code_verifier):
        with _client() as c:
            user_tok = meta_call(c, "GET", f"{self.graph}/oauth/access_token", final=False, params={
                "client_id": self.app_id, "client_secret": self.app_secret, "redirect_uri": redirect_uri,
                "code": code}).json()["access_token"]
            long_tok = meta_call(c, "GET", f"{self.graph}/oauth/access_token", final=False, params={
                "grant_type": "fb_exchange_token", "client_id": self.app_id, "client_secret": self.app_secret,
                "fb_exchange_token": user_tok}).json()["access_token"]
            pages = meta_call(c, "GET", f"{self.graph}/me/accounts", final=False, headers=_auth(long_tok),
                              params={"fields": "id,name,access_token,tasks"}).json().get("data") or []
        # Page tokens derived from a long-lived user token do not expire by time.
        return [ConnectedIdentity(external_id=p["id"], display_name=p.get("name", ""), access_token=p["access_token"],
                                  scopes=list(self.scopes)) for p in pages if p.get("access_token")]

    def whoami(self, creds):
        with _client() as c:
            p = meta_call(c, "GET", f"{self.graph}/{creds.external_account_id}", final=False, retries=2,
                          headers=_auth(creds.access_token), params={"fields": "id,name,link,picture{url}"}).json()
        return Identity(external_id=str(p.get("id") or ""), display_name=p.get("name", ""),
                        profile={"name": p.get("name"), "username": None, "link": p.get("link"),
                                 "avatar_url": ((p.get("picture") or {}).get("data") or {}).get("url")})

    def validate(self, caption, media):
        issues = []
        if len(media) > 1:
            issues.append("Facebook publishes at most one image")
        if len(caption) > FACEBOOK_CAPTION_MAX:
            issues.append(f"caption exceeds {FACEBOOK_CAPTION_MAX} characters")
        return issues

    def publish(self, creds, req, on_progress):
        hdr, page = _auth(creds.access_token), creds.external_account_id
        with _client(60.0) as c:
            if req.media:
                image = req.media[0]
                data = {"message": req.caption, "published": "true"}
                if image.alt_text:
                    data["alt_text_custom"] = image.alt_text[:1000]
                files = None
                if is_public_https(image.url):
                    data["url"] = image.url
                else:  # Meta can't reach private storage: upload the bytes instead
                    ext = {"image/jpeg": "jpg", "image/png": "png"}.get(image.mime, "bin")
                    files = {"source": (f"image.{ext}", image.load_bytes(), image.mime)}
                resp = meta_call(c, "POST", f"{self.graph}/{page}/photos", final=True, data=data, files=files,
                                 headers=hdr)
                body = resp.json()
                post_id = body.get("post_id") or body.get("id")
            else:
                resp = meta_call(c, "POST", f"{self.graph}/{page}/feed", final=True, data={"message": req.caption},
                                 headers=hdr)
                body = resp.json()
                post_id = body.get("id")
        if not post_id:
            raise ProviderError(ERROR_UNKNOWN, "NO_POST_ID", "post accepted without id; reconcile")
        return PublishResult(remote_post_id=post_id, remote_url=f"https://www.facebook.com/{post_id}",
                             provider_request_id=resp.headers.get("x-fb-trace-id"),
                             media_ids=[body["id"]] if req.media and body.get("id") else [])

    def reconcile(self, creds, *, caption, since, container_id=None):
        with _client() as c:
            r = meta_call(c, "GET", f"{self.graph}/{creds.external_account_id}/feed", final=False, retries=2,
                          headers=_auth(creds.access_token), params={
                              "fields": "id,message,created_time,permalink_url", "limit": 25,
                              "since": int(since.timestamp())}).json()
        for p in r.get("data") or []:
            if _norm(p.get("message", "")) == _norm(caption):
                return ReconcileResult(True, p["id"], p.get("permalink_url"), "page feed message match")
        return ReconcileResult(False, evidence="no matching post in page feed")

    def fetch_metrics(self, creds, remote_post_id):
        try:
            with _client() as c:
                r = meta_call(c, "GET", f"{self.graph}/{remote_post_id}", final=False, retries=1,
                              headers=_auth(creds.access_token), params={
                                  "fields": "shares,reactions.summary(true).limit(0),comments.summary(true).limit(0)",
                              }).json()
        except ProviderError:
            return {"likes": None, "comments": None, "shares": None}
        return {"likes": ((r.get("reactions") or {}).get("summary") or {}).get("total_count"),
                "comments": ((r.get("comments") or {}).get("summary") or {}).get("total_count"),
                "shares": (r.get("shares") or {}).get("count", 0)}
