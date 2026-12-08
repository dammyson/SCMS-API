"""In-memory provider used in dry_run mode and tests. Nothing leaves the process.

Tests can script outcomes: ``MockProvider.script["x"] = ["transient", "success"]``.
Outcomes: success | transient | permanent | auth | unknown_after_send | unknown_not_sent.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from datetime import datetime

from app.config import settings
from app.providers.base import (
    ERROR_AUTH,
    ERROR_PERMANENT,
    ERROR_TRANSIENT,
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
)


class MockProvider(ProviderAdapter):
    supports_pkce = True
    supports_revoke = True
    supports_refresh = True
    script: dict[str, list[str]] = defaultdict(list)
    posts: dict[str, list[dict]] = defaultdict(list)  # account -> posts actually "created"

    def __init__(self, platform: str):
        self.platform = platform

    @classmethod
    def reset(cls):
        cls.script.clear()
        cls.posts.clear()

    def authorize_url(self, *, state, redirect_uri, code_challenge):
        return f"{redirect_uri}?code=mock-code&state={state}"

    def exchange_code(self, *, code, redirect_uri, code_verifier):
        if code != "mock-code":
            raise ProviderError(ERROR_PERMANENT, "BAD_CODE", "invalid authorization code")
        return [ConnectedIdentity(external_id=f"mock-{self.platform}-1", display_name=f"Mock {self.platform}",
                                  access_token="mock-access-" + uuid.uuid4().hex, refresh_token="mock-refresh",
                                  expires_in=7200, scopes=["mock.write"])]

    def refresh(self, creds):
        return TokenRefresh("mock-access-" + uuid.uuid4().hex, creds.refresh_token, 7200)

    def revoke(self, creds):
        return True

    def whoami(self, creds):
        if not creds.access_token:
            raise ProviderError(ERROR_AUTH, "UNAUTHORIZED", "mock token missing", http_status=401)
        return Identity(external_id=creds.external_account_id, display_name=f"Mock {self.platform}")

    def validate(self, caption, media):
        return [] if caption or media else ["empty post"]

    def publish(self, creds: AccountCreds, req: PublishRequest, on_progress):
        outcome = self.script[self.platform].pop(0) if self.script[self.platform] else "success"
        container = f"ctr-{uuid.uuid4().hex[:8]}" if self.platform == "instagram" else None
        if container:
            on_progress(container_id=container)
        if outcome == "transient":
            raise ProviderError(ERROR_TRANSIENT, "RATE_LIMITED", "mock rate limit", retry_after=1, http_status=429)
        if outcome == "permanent":
            raise ProviderError(ERROR_PERMANENT, "HTTP_400", "mock validation failure", http_status=400)
        if outcome == "auth":
            raise ProviderError(ERROR_AUTH, "UNAUTHORIZED", "mock token revoked", http_status=401)
        if outcome == "unknown_not_sent":
            raise ProviderError(ERROR_UNKNOWN, "TIMEOUT_AFTER_SEND", "mock timeout (not created)")
        post_id = f"{self.platform}-{uuid.uuid4().hex[:12]}"
        self.posts[creds.external_account_id].append(
            {"id": post_id, "caption": req.caption, "key": req.idempotency_key, "at": datetime.now().isoformat(),
             "media": len(req.media), "reply_to": req.reply_to_remote_id})
        if outcome == "unknown_after_send":
            raise ProviderError(ERROR_UNKNOWN, "TIMEOUT_AFTER_SEND", "mock timeout (created)")
        return PublishResult(remote_post_id=post_id, remote_url=f"https://mock.{self.platform}/{post_id}",
                             provider_request_id=f"req-{uuid.uuid4().hex[:8]}", container_id=container)

    def reconcile(self, creds, *, caption, since, container_id=None):
        for p in self.posts.get(creds.external_account_id, []):
            if p["caption"] == caption:
                return ReconcileResult(True, p["id"], f"https://mock.{self.platform}/{p['id']}", "caption match")
        return ReconcileResult(False, evidence="no matching post in account history")

    def fetch_metrics(self, creds, remote_post_id):
        n = sum(ord(c) for c in remote_post_id) % 100
        return {"impressions": float(n * 10), "likes": float(n), "comments": float(n // 5),
                "shares": None if self.platform == "instagram" and settings.env == "test" else float(n // 3)}
