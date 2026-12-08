"""X (Twitter) API v2 adapter: OAuth 2.0 authorization code + PKCE, user context.

Endpoints follow the official docs (create post, media upload, OAuth 2.0 PKCE). Verify the
pinned endpoints, scopes, limits and pricing in the X developer console before go-live.
"""

from __future__ import annotations

from datetime import UTC, datetime
from urllib.parse import urlencode

import httpx

from app.providers.base import (
    ERROR_PERMANENT,
    ERROR_UNKNOWN,
    AccountCreds,
    ConnectedIdentity,
    Identity,
    ProviderAdapter,
    ProviderError,
    PublishRequest,
    PublishResult,
    ReconcileResult,
    TokenRefresh,
    http_call,
)

AUTHORIZE_URL = "https://x.com/i/oauth2/authorize"


class XAdapter(ProviderAdapter):
    platform = "x"
    scopes = ["tweet.read", "tweet.write", "users.read", "offline.access", "media.write"]
    supports_pkce = True
    supports_revoke = True
    supports_refresh = True

    def __init__(self, api_base: str, client_id: str, client_secret: str | None,
                 scopes: list[str] | None = None):
        self.api = api_base.rstrip("/")
        self.client_id, self.client_secret = client_id, client_secret
        if scopes:
            self.scopes = scopes

    @property
    def configured(self) -> bool:
        return bool(self.client_id)

    def _client(self, token: str | None = None) -> httpx.Client:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        return httpx.Client(timeout=httpx.Timeout(30.0, connect=10.0), headers=headers)

    def _basic(self):
        return (self.client_id, self.client_secret) if self.client_secret else None

    # --- OAuth ----------------------------------------------------------------
    def authorize_url(self, *, state, redirect_uri, code_challenge):
        return AUTHORIZE_URL + "?" + urlencode({
            "response_type": "code", "client_id": self.client_id, "redirect_uri": redirect_uri,
            "scope": " ".join(self.scopes), "state": state, "code_challenge": code_challenge,
            "code_challenge_method": "S256"})

    def exchange_code(self, *, code, redirect_uri, code_verifier):
        with self._client() as c:
            r = http_call(c, "POST", f"{self.api}/2/oauth2/token", final=False, auth=self._basic(), data={
                "code": code, "grant_type": "authorization_code", "redirect_uri": redirect_uri,
                "code_verifier": code_verifier, "client_id": self.client_id}).json()
        me = self.whoami(AccountCreds("", r["access_token"]))
        return [ConnectedIdentity(external_id=me.external_id, display_name=me.display_name, profile=me.profile,
                                  access_token=r["access_token"], refresh_token=r.get("refresh_token"),
                                  expires_in=r.get("expires_in"), scopes=r.get("scope", "").split())]

    def whoami(self, creds):
        with self._client(creds.access_token) as c:
            me = http_call(c, "GET", f"{self.api}/2/users/me", final=False,
                           params={"user.fields": "name,username,profile_image_url,verified,verified_type"}
                           ).json().get("data") or {}
        if not me.get("id"):
            raise ProviderError(ERROR_PERMANENT, "NO_USER", "X returned no user for this token")
        avatar = me.get("profile_image_url") or None
        profile = {"name": me.get("name") or me.get("username", ""), "username": me.get("username", ""),
                   # X serves a 48px "_normal" image by default; the 400px one stays sharp in previews.
                   "avatar_url": avatar.replace("_normal.", "_400x400.") if avatar else None,
                   "verified": bool(me.get("verified")), "verified_type": me.get("verified_type")}
        return Identity(external_id=me["id"], display_name="@" + me.get("username", ""), profile=profile)

    def refresh(self, creds):
        if not creds.refresh_token:
            return super().refresh(creds)
        with self._client() as c:
            r = http_call(c, "POST", f"{self.api}/2/oauth2/token", final=False, auth=self._basic(), data={
                "refresh_token": creds.refresh_token, "grant_type": "refresh_token",
                "client_id": self.client_id}).json()
        return TokenRefresh(r["access_token"], r.get("refresh_token", creds.refresh_token), r.get("expires_in"))

    def revoke(self, creds):
        if not creds.access_token:
            return False
        with self._client() as c:
            http_call(c, "POST", f"{self.api}/2/oauth2/revoke", final=False, auth=self._basic(), data={
                "token": creds.access_token, "token_type_hint": "access_token", "client_id": self.client_id})
        return True

    # --- publishing -----------------------------------------------------------
    def validate(self, caption, media):
        issues = []
        if len(caption) > 280:
            issues.append("caption exceeds 280 characters")
        if len(media) > 4:
            issues.append("at most 4 images")
        return issues

    def publish(self, creds: AccountCreds, req: PublishRequest, on_progress):
        media_ids: list[str] = []
        with self._client(creds.access_token) as c:
            for m in req.media:
                r = http_call(c, "POST", f"{self.api}/2/media/upload", final=False,
                              files={"media": ("image", m.load_bytes(), m.mime)},
                              data={"media_category": "tweet_image", "media_type": m.mime}).json()
                mid = str((r.get("data") or {}).get("id") or r.get("media_id_string") or "")
                if not mid:
                    raise ProviderError(ERROR_PERMANENT, "MEDIA_UPLOAD_NO_ID", "media upload returned no id")
                media_ids.append(mid)
                if m.alt_text:
                    http_call(c, "POST", f"{self.api}/2/media/metadata", final=False,
                              json={"id": mid, "metadata": {"alt_text": {"text": m.alt_text[:1000]}}})
            if media_ids:
                on_progress(media_ids=media_ids)
            body: dict = {"text": req.caption}
            if media_ids:
                body["media"] = {"media_ids": media_ids}
            if req.reply_to_remote_id:
                body["reply"] = {"in_reply_to_tweet_id": req.reply_to_remote_id}
            resp = http_call(c, "POST", f"{self.api}/2/tweets", final=True, json=body)
        data = resp.json().get("data") or {}
        if not data.get("id"):
            raise ProviderError(ERROR_UNKNOWN, "NO_POST_ID", "post accepted without id; reconcile")
        return PublishResult(remote_post_id=data["id"], remote_url=f"https://x.com/i/web/status/{data['id']}",
                             provider_request_id=resp.headers.get("x-transaction-id"), media_ids=media_ids)

    def reconcile(self, creds, *, caption, since, container_id=None):
        params = {"max_results": 20, "tweet.fields": "created_at,text",
                  "start_time": since.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}
        with self._client(creds.access_token) as c:
            r = http_call(c, "GET", f"{self.api}/2/users/{creds.external_account_id}/tweets", final=False,
                          params=params).json()
        for t in r.get("data") or []:
            if _same_text(t.get("text", ""), caption):
                return ReconcileResult(True, t["id"], f"https://x.com/i/web/status/{t['id']}", "timeline text match")
        return ReconcileResult(False, evidence=f"no match in timeline since {since.isoformat()}")

    def fetch_metrics(self, creds, remote_post_id):
        with self._client(creds.access_token) as c:
            r = http_call(c, "GET", f"{self.api}/2/tweets/{remote_post_id}", final=False,
                          params={"tweet.fields": "public_metrics"}).json()
        pm = (r.get("data") or {}).get("public_metrics") or {}
        return {"impressions": pm.get("impression_count"), "likes": pm.get("like_count"),
                "comments": pm.get("reply_count"), "shares": pm.get("retweet_count")}


def _same_text(a: str, b: str) -> bool:
    # X rewrites links (t.co) and may append media links; compare the leading text.
    norm = lambda s: " ".join(w for w in s.split() if not w.startswith("http"))  # noqa: E731
    return norm(a)[:200] == norm(b)[:200]


def now_utc() -> datetime:
    return datetime.now(UTC)
