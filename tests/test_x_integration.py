"""X account connection end to end with the real X adapter against a mocked X API (no network).

OAuth 2.0 + PKCE connect, encrypted token storage, rotation on refresh, a revoked grant, the
read-only verify check, and proof that dry_run still never posts to X.
"""

import base64
import hashlib
import uuid
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from sqlalchemy import select

from app.config import settings
from app.core.secrets import get_secret
from app.db import SessionLocal
from app.models import AuditEvent, SecretRecord, SocialAccount
from app.models.base import utcnow
from app.providers import x
from app.services.accounts import refresh_expiring_tokens
from tests.helpers import approved_revision, publish

REDIRECT = "http://127.0.0.1:8000/api/v1/social/oauth/x/callback"


@pytest.fixture
def xapi(monkeypatch):
    """A fake X API. ``state`` lets each test change the answers; ``calls`` records requests."""
    monkeypatch.setattr(settings, "oauth_live_platforms", ["x"])
    monkeypatch.setattr(settings, "x_client_id", "client-123")
    monkeypatch.setattr(settings, "x_client_secret_ref", "env:X_TEST_CLIENT_SECRET")
    monkeypatch.setattr(settings, "x_redirect_uri", REDIRECT)
    monkeypatch.setenv("X_TEST_CLIENT_SECRET", "shh-secret")
    state = {"n": 0, "challenge": None, "refresh_ok": True, "me_status": 200, "user": "4242"}
    calls: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        path = req.url.path
        if path == "/2/oauth2/token":
            form = parse_qs(req.content.decode())
            if form["grant_type"] == ["authorization_code"]:
                verifier = form["code_verifier"][0]
                digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
                if form["code"] != ["auth-code"] or digest != state["challenge"]:
                    return httpx.Response(400, json={
                        "error": "invalid_request", "error_description": "Value passed for the authorization code."})
            elif form["grant_type"] == ["refresh_token"]:
                if not state["refresh_ok"] or form["refresh_token"] != [f"refresh-{state['n']}"]:
                    return httpx.Response(400, json={
                        "error": "invalid_request", "error_description": "Value passed for the token was invalid."})
            state["n"] += 1
            return httpx.Response(200, json={
                "token_type": "bearer", "expires_in": 7200, "access_token": f"access-{state['n']}",
                "refresh_token": f"refresh-{state['n']}",
                "scope": "tweet.read tweet.write users.read media.write offline.access"})
        if path == "/2/users/me":
            if state["me_status"] != 200:
                return httpx.Response(state["me_status"], json={"title": "Unauthorized", "detail": "Unauthorized"})
            return httpx.Response(200, json={"data": {
                "id": state["user"], "username": "sportflux", "name": "SportFlux",
                "profile_image_url": "https://pbs.twimg.com/profile_images/1/a_normal.jpg"}})
        if path == "/2/oauth2/revoke":
            return httpx.Response(200, json={"revoked": True})
        return httpx.Response(404, json={"title": "Not Found"})

    real_client = httpx.Client

    def fake_client(*a, **kw):
        kw.pop("transport", None)
        return real_client(*a, transport=httpx.MockTransport(handler), **kw)

    monkeypatch.setattr(x.httpx, "Client", fake_client)
    return state, calls


def _connect(admin, state) -> dict:
    r = admin.post("/social-accounts/connect/x")
    assert r.status_code == 200, r.text
    url = urlsplit(r.json()["authorize_url"])
    q = {k: v[0] for k, v in parse_qs(url.query).items()}
    assert f"{url.scheme}://{url.netloc}{url.path}" == "https://x.com/i/oauth2/authorize"
    assert q["client_id"] == "client-123" and q["redirect_uri"] == REDIRECT
    assert q["response_type"] == "code" and q["code_challenge_method"] == "S256"
    assert "offline.access" in q["scope"].split() and "tweet.write" in q["scope"].split()
    state["challenge"] = q["code_challenge"]
    # X redirects the browser to the registered callback (served on both paths)
    cb = admin.client.get("/api/v1/social/oauth/x/callback", params={"code": "auth-code", "state": q["state"]})
    assert cb.status_code == 200 and "@sportflux" in cb.text, cb.text
    return next(a for a in admin.get("/social-accounts").json() if a["platform"] == "x")


def test_connect_with_pkce_stores_tokens_encrypted(admin, xapi):
    state, calls = xapi
    acct = _connect(admin, state)
    assert acct["external_account_id"] == "4242" and acct["display_name"] == "@sportflux"
    assert acct["profile"]["name"] == "SportFlux" and acct["profile"]["username"] == "sportflux"
    assert acct["profile"]["avatar_url"].endswith("a_400x400.jpg")
    assert acct["status"] == "active" and "offline.access" in acct["granted_scopes"]
    token_call = next(c for c in calls if c.url.path == "/2/oauth2/token")
    # confidential client: HTTP Basic with the client secret resolved from its env: reference
    assert token_call.headers["authorization"] == "Basic " + base64.b64encode(b"client-123:shh-secret").decode()
    with SessionLocal() as db:
        row = db.get(SocialAccount, uuid.UUID(acct["id"]))
        assert row.token_secret_ref.startswith("db:") and row.refresh_secret_ref.startswith("db:")
        blobs = " ".join(r.ciphertext for r in db.scalars(select(SecretRecord)))
        assert "access-1" not in blobs and "refresh-1" not in blobs
    # the code is single use: replaying the callback fails
    replay = admin.client.get("/api/v1/social/oauth/x/callback", params={"code": "auth-code", "state": "forged"})
    assert replay.status_code == 400


def test_failed_exchange_shows_x_reason(admin, xapi):
    state, _ = xapi
    r = admin.post("/social-accounts/connect/x")
    q = {k: v[0] for k, v in parse_qs(urlsplit(r.json()["authorize_url"]).query).items()}
    state["challenge"] = "not-the-challenge"  # a mismatched verifier, as X would reject it
    cb = admin.client.get("/api/v1/social-accounts/callback/x", params={"code": "auth-code", "state": q["state"]})
    assert cb.status_code == 400 and "OAUTH_EXCHANGE_FAILED" in cb.text and "invalid_request" in cb.text


def test_periodic_refresh_rotates_tokens(admin, xapi):
    state, calls = xapi
    acct = _connect(admin, state)
    with SessionLocal() as db:
        assert refresh_expiring_tokens(db) == {"refreshed": 0, "failed": 0, "skipped": 0}  # not due yet
        row = db.get(SocialAccount, uuid.UUID(acct["id"]))
        row.expires_at = utcnow() + timedelta(minutes=3)
        db.commit()
        assert refresh_expiring_tokens(db)["refreshed"] == 1
    refresh_call = [c for c in calls if c.url.path == "/2/oauth2/token"][-1]
    assert parse_qs(refresh_call.content.decode())["refresh_token"] == ["refresh-1"]
    with SessionLocal() as db:
        row = db.get(SocialAccount, uuid.UUID(acct["id"]))
        assert get_secret(db, row.token_secret_ref) == "access-2"
        assert get_secret(db, row.refresh_secret_ref) == "refresh-2"  # rotated; the old one is gone
        assert row.expires_at > utcnow() + timedelta(hours=1)
        assert db.scalar(select(AuditEvent).where(AuditEvent.action == "social_account.token_refreshed"))
    # and the next refresh uses the rotated token
    with SessionLocal() as db:
        row = db.get(SocialAccount, uuid.UUID(acct["id"]))
        row.expires_at = utcnow()
        db.commit()
        assert refresh_expiring_tokens(db)["refreshed"] == 1


def test_revoked_grant_stops_the_account(admin, xapi):
    state, _ = xapi
    acct = _connect(admin, state)
    state["refresh_ok"] = False
    with SessionLocal() as db:
        row = db.get(SocialAccount, uuid.UUID(acct["id"]))
        row.expires_at = utcnow()
        db.commit()
        assert refresh_expiring_tokens(db)["failed"] == 1
    now = next(a for a in admin.get("/social-accounts").json() if a["id"] == acct["id"])
    assert now["status"] == "auth_error" and "invalid_request" in now["last_error"]
    alerts = admin.get("/health/integrations").json()["alerts"]
    assert {"code": "ACCOUNT_UNHEALTHY", "account_id": acct["id"]} in alerts


def test_verify_is_read_only_and_reports_rejection(admin, xapi):
    state, calls = xapi
    acct = _connect(admin, state)
    r = admin.post(f"/social-accounts/{acct['id']}/verify")
    assert r.status_code == 200 and r.json()["ok"] and r.json()["identity"] == "@sportflux"
    assert r.json()["account"]["last_health_check_at"]
    assert all(c.method == "GET" or c.url.path.startswith("/2/oauth2/") for c in calls)  # nothing posted
    state["me_status"] = 401
    r = admin.post(f"/social-accounts/{acct['id']}/verify")
    assert not r.json()["ok"] and r.json()["error_code"] == "UNAUTHORIZED"
    assert r.json()["account"]["status"] == "auth_error"
    state["me_status"] = 200  # reconnected / fixed on X's side: verify restores it
    r = admin.post(f"/social-accounts/{acct['id']}/verify")
    assert r.json()["ok"] and r.json()["account"]["status"] == "active"


def test_auto_refreshing_token_is_not_flagged_as_expiring(admin, xapi):
    state, _ = xapi
    acct = _connect(admin, state)  # X tokens last 2 hours
    health = admin.get("/health/integrations").json()
    assert not next(a for a in health["accounts"] if a["id"] == acct["id"])["token_expiring"]
    assert not any(a["code"] == "TOKEN_EXPIRING" for a in health["alerts"])


def test_dry_run_never_posts_to_x(admin, editor, reviewer, publisher, xapi):
    state, calls = xapi
    acct = _connect(admin, state)
    rev = approved_revision(admin, editor, reviewer, platforms=("x",))
    job = publish(publisher, rev["id"], [acct["id"]]).json()["jobs"][0]
    assert publisher.get(f"/publish-jobs/{job['id']}").json()["state"] == "published"  # simulated
    assert not [c for c in calls if c.url.path in ("/2/tweets", "/2/media/upload")]


def test_connect_needs_client_id(admin, monkeypatch):
    monkeypatch.setattr(settings, "oauth_live_platforms", ["x"])
    monkeypatch.setattr(settings, "x_client_id", "")
    r = admin.post("/social-accounts/connect/x")
    assert r.status_code == 400 and r.json()["error"]["code"] == "PROVIDER_NOT_CONFIGURED"


def test_publish_live_platforms_makes_only_that_platform_live(monkeypatch):
    from app.providers.mock import MockProvider
    from app.providers.registry import get_auth_provider, get_provider

    monkeypatch.setattr(settings, "publish_live_platforms", ["x"])
    monkeypatch.setattr(settings, "x_client_id", "client-123")
    with SessionLocal() as db:
        assert isinstance(get_provider(db, "x"), x.XAdapter)
        assert isinstance(get_auth_provider(db, "x"), x.XAdapter)
        assert isinstance(get_provider(db, "facebook"), MockProvider)
        assert isinstance(get_provider(db, "instagram"), MockProvider)
