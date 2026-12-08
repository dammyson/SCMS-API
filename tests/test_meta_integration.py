"""Facebook Page + Instagram publishing against a fake Graph API (no network, nothing is posted).

Covers the adapters (request shape, token handling, error mapping, bounded retries, reconcile),
the read-only credential check, environment-credential accounts, and the full approval → publish
pipeline: success on every platform, permission failure, expired token, duplicate prevention and
partial failure across platforms.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select

from app.config import settings
from app.db import SessionLocal
from app.models import PublishJob, SocialAccount
from app.providers import base, meta
from app.providers.base import AccountCreds, MediaRef, ProviderError, PublishRequest
from app.providers.mock import MockProvider
from app.services import meta_integration
from tests.helpers import approved_revision, connect, publish

V = "v27.0"
PAGE, IG = "1111", "17840000000000001"
PAGE_TOKEN = "EAAPAGEtoken" + "x" * 40
IG_TOKEN = "EAASYSUSERtoken" + "y" * 40
SYS_TOKEN = "EAASYSINSPECT" + "z" * 40
TOKENS = (PAGE_TOKEN, IG_TOKEN, SYS_TOKEN)


def graph_err(code, sub=None, msg="error", status=400, **extra):
    e = {"message": msg, "type": "OAuthException", "code": code, "fbtrace_id": "trace1", **extra}
    if sub:
        e["error_subcode"] = sub
    return httpx.Response(status, json={"error": e})


@pytest.fixture
def graph(monkeypatch):
    """A fake Graph API. ``routes[(method, path)]`` answers; ``calls`` records every request."""
    calls: list[httpx.Request] = []
    routes: dict = {}

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        fn = routes.get((req.method, req.url.path))
        if fn is None:
            return graph_err(100, msg=f"no route {req.method} {req.url.path}")
        return fn(req) if callable(fn) else fn

    real = httpx.Client

    def fake_client(*a, **kw):
        kw.pop("transport", None)
        return real(*a, transport=httpx.MockTransport(handler), **kw)

    monkeypatch.setattr(meta.httpx, "Client", fake_client)
    monkeypatch.setattr(meta, "_sleep", lambda s: None)
    monkeypatch.setattr(settings, "meta_graph_version", V)
    return routes, calls


def _req(media=0, url="https://cdn.example.com/card.jpg?sig=1", mime="image/jpeg"):
    return PublishRequest(caption="FT: North City 2-1 East United.", idempotency_key="k", media=[
        MediaRef(url=url, mime=mime, alt_text="score graphic", load_bytes=lambda: b"\xff\xd8jpeg")
        for _ in range(media)])


def _form(req: httpx.Request) -> dict:
    return dict(httpx.QueryParams(req.content.decode()))


def _no_tokens_leak(calls):
    for c in calls:
        assert not any(t in str(c.url) for t in (PAGE_TOKEN, IG_TOKEN)), "token must not be in a URL"
        assert c.headers["authorization"].startswith("Bearer ")


def _ig_happy(routes, media_id="media9"):
    routes[("POST", f"/{V}/{IG}/media")] = httpx.Response(200, json={"id": "ctr1"})
    routes[("GET", f"/{V}/ctr1")] = httpx.Response(200, json={"status_code": "FINISHED"})
    routes[("POST", f"/{V}/{IG}/media_publish")] = httpx.Response(200, json={"id": media_id})
    routes[("GET", f"/{V}/{media_id}")] = httpx.Response(200, json={"permalink": "https://instagram.com/p/x"})


# --- adapters -----------------------------------------------------------------------------

def test_facebook_text_and_image_posts(graph):
    routes, calls = graph
    routes[("POST", f"/{V}/{PAGE}/feed")] = httpx.Response(200, json={"id": f"{PAGE}_1"})
    routes[("POST", f"/{V}/{PAGE}/photos")] = httpx.Response(200, json={"id": "ph1", "post_id": f"{PAGE}_2"})
    fb = meta.FacebookPageAdapter(V, "app", None)
    creds = AccountCreds(PAGE, PAGE_TOKEN)
    assert fb.publish(creds, _req(), lambda **k: None).remote_post_id == f"{PAGE}_1"
    assert _form(calls[-1])["message"].startswith("FT:")
    res = fb.publish(creds, _req(media=1), lambda **k: None)  # public URL: Meta fetches it
    assert res.remote_post_id == f"{PAGE}_2" and res.media_ids == ["ph1"]
    assert _form(calls[-1])["url"].startswith("https://cdn.example.com")
    fb.publish(creds, _req(media=1, url="http://localhost:8000/files/card.png", mime="image/png"), lambda **k: None)
    body = calls[-1].content
    assert b'name="source"' in body and b"jpeg" in body and b"localhost" not in body  # bytes uploaded instead
    _no_tokens_leak(calls)


def test_instagram_single_image_flow_on_facebook_host(graph):
    routes, calls = graph
    _ig_happy(routes)
    progress = {}
    res = meta.InstagramAdapter(V, "", None).publish(AccountCreds(IG, IG_TOKEN), _req(media=1),
                                                      lambda **k: progress.update(k))
    assert res.remote_post_id == "media9" and res.container_id == "ctr1" and progress == {"container_id": "ctr1"}
    assert all(c.url.host == "graph.facebook.com" for c in calls)
    create = _form(calls[0])
    assert create["image_url"].startswith("https://") and create["alt_text"] == "score graphic"
    assert _form(calls[2]) == {"creation_id": "ctr1"}
    _no_tokens_leak(calls)


def test_instagram_login_tokens_use_instagram_host(graph):
    routes, calls = graph
    _ig_happy(routes)
    meta.InstagramAdapter(V, "", None).publish(AccountCreds(IG, "IGAAtoken" + "q" * 30), _req(media=1),
                                               lambda **k: None)
    assert calls[0].url.host == "graph.instagram.com"


@pytest.mark.parametrize(("url", "mime", "code"), [
    ("http://localhost:8000/files/a.jpg", "image/jpeg", "MEDIA_NOT_PUBLIC"),
    ("https://10.0.0.5/a.jpg", "image/jpeg", "MEDIA_NOT_PUBLIC"),
    ("https://cdn.example.com/a.png", "image/png", "MEDIA_FORMAT"),
])
def test_instagram_media_rules_checked_before_calling_meta(graph, url, mime, code):
    _, calls = graph
    with pytest.raises(ProviderError) as e:
        meta.InstagramAdapter(V, "", None).publish(AccountCreds(IG, IG_TOKEN), _req(1, url, mime), lambda **k: None)
    assert e.value.code == code and e.value.kind == base.ERROR_PERMANENT and calls == []


@pytest.mark.parametrize(("resp", "final", "kind", "code"), [
    (graph_err(190, 463, "Error validating access token: Session has expired"), True, "auth", "TOKEN_EXPIRED"),
    (graph_err(190, msg="Invalid OAuth access token"), False, "auth", "TOKEN_INVALID"),
    (graph_err(200, msg="Requires pages_manage_posts permission", status=403), True, "auth", "PERMISSION_DENIED"),
    (graph_err(10, msg="Application does not have permission"), True, "auth", "PERMISSION_DENIED"),
    (graph_err(4, msg="Application request limit reached"), True, "transient", "RATE_LIMITED"),
    (graph_err(9, 2207042, "Content publishing limit reached"), True, "transient", "RATE_LIMITED"),
    (graph_err(506, msg="Duplicate status message"), True, "permanent", "DUPLICATE_POST"),
    (graph_err(9004, 2207052, "Media could not be fetched from URI"), False, "permanent", "MEDIA_INVALID"),
    (graph_err(2, msg="Service temporarily unavailable", status=500, is_transient=True), False, "transient",
     "META_TEMPORARY_ERROR"),
    (graph_err(2, msg="Service temporarily unavailable", status=500, is_transient=True), True, "unknown",
     "META_ERROR_AFTER_SEND"),
])
def test_graph_error_mapping(resp, final, kind, code):
    err = meta.graph_error(resp, final, None)
    assert (err.kind, err.code) == (kind, code)
    assert err.provider_request_id == "trace1"


def test_errors_never_carry_tokens():
    err = meta.graph_error(graph_err(190, msg=f"Bad token {PAGE_TOKEN}"), False, None)
    assert PAGE_TOKEN not in err.message and "[redacted]" in err.message


def test_safe_requests_retry_with_backoff_but_post_creation_never_does(graph, monkeypatch):
    routes, calls = graph
    waits = []
    monkeypatch.setattr(meta, "_sleep", waits.append)
    n = {"create": 0}

    def flaky_create(_req):
        n["create"] += 1
        if n["create"] < 3:
            return graph_err(2, status=500, is_transient=True)
        return httpx.Response(200, json={"id": "ctr1"})

    routes[("POST", f"/{V}/{IG}/media")] = flaky_create
    routes[("GET", f"/{V}/ctr1")] = httpx.Response(200, json={"status_code": "FINISHED"})

    def timeout(_req):
        raise httpx.ReadTimeout("no answer")

    routes[("POST", f"/{V}/{IG}/media_publish")] = timeout
    with pytest.raises(ProviderError) as e:
        meta.InstagramAdapter(V, "", None).publish(AccountCreds(IG, IG_TOKEN), _req(media=1), lambda **k: None)
    assert n["create"] == 3 and waits[:2] == [0.5, 1.0]  # container creation retried with backoff
    assert e.value.kind == base.ERROR_UNKNOWN  # publish timed out: reconcile, don't repost
    assert sum(1 for c in calls if c.url.path.endswith("/media_publish")) == 1


def test_instagram_reconcile_uses_container_status(graph):
    routes, _ = graph
    ig = meta.InstagramAdapter(V, "", None)
    since = datetime.now(UTC) - timedelta(minutes=5)
    routes[("GET", f"/{V}/ctr1")] = httpx.Response(200, json={"status_code": "FINISHED"})
    assert ig.reconcile(AccountCreds(IG, IG_TOKEN), caption="x", since=since, container_id="ctr1").found is False
    routes[("GET", f"/{V}/ctr1")] = httpx.Response(200, json={"status_code": "PUBLISHED"})
    routes[("GET", f"/{V}/{IG}/media")] = httpx.Response(200, json={"data": [
        {"id": "m7", "caption": "FT: North  City 2-1 East United.", "permalink": "https://ig/p/7",
         "timestamp": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S+0000")}]})
    res = ig.reconcile(AccountCreds(IG, IG_TOKEN), caption="FT: North City 2-1 East United.", since=since,
                       container_id="ctr1")
    assert res.found is True and res.remote_post_id == "m7"


# --- credential check -------------------------------------------------------------------

def _debug(token_type, scopes, valid=True, expires_at=0):
    return {"data": {"app_id": "999", "type": token_type, "is_valid": valid, "expires_at": expires_at,
                     "scopes": scopes, "granular_scopes": [{"scope": s} for s in scopes]}}


@pytest.fixture
def meta_env(graph, monkeypatch):
    routes, calls = graph
    monkeypatch.setattr(settings, "meta_app_id", "999")
    monkeypatch.setattr(settings, "facebook_page_id", PAGE)
    monkeypatch.setattr(settings, "instagram_account_id", IG)
    monkeypatch.setenv("FACEBOOK_PAGE_ACCESS_TOKEN", PAGE_TOKEN)
    monkeypatch.setenv("INSTAGRAM_ACCESS_TOKEN", IG_TOKEN)
    monkeypatch.setenv("META_SYSTEM_USER_ACCESS_TOKEN", SYS_TOKEN)
    monkeypatch.setattr(meta_integration, "_media_public", lambda: True)
    state = {"page_type": "PAGE", "ig_valid": True}

    def debug(req):
        tok = req.url.params["input_token"]
        if tok == PAGE_TOKEN:
            return httpx.Response(200, json=_debug(state["page_type"], ["pages_manage_posts", "pages_read_engagement",
                                                                         "pages_show_list"]))
        return httpx.Response(200, json=_debug("SYSTEM_USER", ["instagram_basic", "instagram_content_publish"],
                                               valid=state["ig_valid"]))

    routes[("GET", f"/{V}/debug_token")] = debug
    routes[("GET", f"/{V}/{PAGE}")] = httpx.Response(200, json={"id": PAGE, "name": "SportFlux",
                                                                "link": "https://facebook.com/sf"})
    routes[("GET", f"/{V}/{IG}")] = httpx.Response(200, json={"id": IG, "username": "sportflux", "name": "SF"})
    routes[("GET", f"/{V}/{IG}/content_publishing_limit")] = httpx.Response(200, json={
        "data": [{"quota_usage": 3, "config": {"quota_total": 100}}]})
    return routes, calls, state


def test_credential_check_is_read_only_and_sanitized(meta_env):
    _, calls, _ = meta_env
    out = meta_integration.check_credentials()
    assert out["facebook"]["ok"] and out["facebook"]["account"]["name"] == "SportFlux"
    assert out["instagram"]["ok"] and out["instagram"]["quota"] == {"used_last_24h": 3, "limit_24h": 100}
    assert out["instagram"]["host"] == "graph.facebook.com" and out["instagram"]["token"]["type"] == "SYSTEM_USER"
    assert {c.method for c in calls} == {"GET"}  # nothing is created
    dumped = json.dumps(out)
    assert not any(t in dumped for t in TOKENS)


def test_credential_check_flags_wrong_token_type_and_invalid_token(meta_env):
    _, _, state = meta_env
    state["page_type"], state["ig_valid"] = "USER", False
    out = meta_integration.check_credentials()
    assert not out["facebook"]["ok"] and any("USER token" in p for p in out["facebook"]["problems"])
    assert not out["instagram"]["ok"] and any("invalid or expired" in p for p in out["instagram"]["problems"])


def test_check_endpoint_requires_account_admin(admin, viewer, meta_env):
    assert viewer.get("/integrations/meta/check").status_code == 403
    r = admin.get("/integrations/meta/check")
    assert r.status_code == 200 and r.json()["facebook"]["ok"]
    assert not any(t in r.text for t in TOKENS)


# --- the publishing pipeline -------------------------------------------------------------

@pytest.fixture
def live_meta(admin, meta_env, monkeypatch):
    """Env-credential accounts registered; Facebook + Instagram 'live' against the fake Graph; X stays mock."""
    routes, calls, state = meta_env
    monkeypatch.setattr(settings, "publish_live_platforms", ["facebook", "instagram"])
    monkeypatch.setattr(meta, "is_public_https", lambda url: True)  # stands in for public S3 storage
    r = admin.post("/integrations/meta/connect")
    assert r.status_code == 200, r.text
    accts = {a["platform"]: a for a in r.json()["accounts"]}
    assert set(accts) == {"facebook", "instagram"} and all(a["status"] == "active" for a in accts.values())
    with SessionLocal() as db:
        refs = {a.platform: a.token_secret_ref for a in db.scalars(select(SocialAccount))}
    assert refs["facebook"] == "env:FACEBOOK_PAGE_ACCESS_TOKEN" and refs["instagram"] == "env:INSTAGRAM_ACCESS_TOKEN"
    routes[("POST", f"/{V}/{PAGE}/photos")] = httpx.Response(200, json={"id": "ph1", "post_id": f"{PAGE}_9"})
    _ig_happy(routes)
    return routes, calls, accts


def _jobs(publisher, response):
    return {j["platform"]: publisher.get(f"/publish-jobs/{j['id']}").json() for j in response.json()["jobs"]}


def _posts(calls):
    return [c for c in calls if c.method == "POST" and c.url.path.endswith(("/feed", "/photos", "/media_publish"))]


def test_publish_to_all_three_platforms(admin, editor, reviewer, publisher, live_meta):
    _, calls, accts = live_meta
    rev = approved_revision(admin, editor, reviewer)
    x_acct = connect(admin, "x")
    r = publish(publisher, rev["id"], [x_acct["id"], accts["facebook"]["id"], accts["instagram"]["id"]])
    assert r.status_code == 202, r.text
    jobs = _jobs(publisher, r)
    assert {p: j["state"] for p, j in jobs.items()} == {"x": "published", "facebook": "published",
                                                         "instagram": "published"}
    assert jobs["facebook"]["remote_post_id"] == f"{PAGE}_9"
    assert jobs["instagram"]["remote_post_id"] == "media9"
    assert jobs["instagram"]["attempts"][0]["remote_container_id"] == "ctr1"
    ig_create = next(c for c in calls if c.url.path.endswith(f"/{IG}/media"))
    assert ".jpg" in _form(ig_create)["image_url"]  # the PNG card was converted for Instagram
    caps = {v["platform"]: v["caption"] for v in rev["variants"]}
    assert _form(ig_create)["caption"] == caps["instagram"]  # platform-specific captions
    assert len(_posts(calls)) == 2 and sum(len(v) for v in MockProvider.posts.values()) == 1
    _no_tokens_leak([c for c in calls if c.url.path != f"/{V}/debug_token"])


def test_partial_failure_and_permission_error(admin, editor, reviewer, publisher, live_meta):
    routes, calls, accts = live_meta
    routes[("POST", f"/{V}/{IG}/media")] = graph_err(10, msg="Application does not have permission for this action")
    rev = approved_revision(admin, editor, reviewer)
    x_acct = connect(admin, "x")
    r = publish(publisher, rev["id"], [x_acct["id"], accts["facebook"]["id"], accts["instagram"]["id"]])
    jobs = _jobs(publisher, r)
    assert jobs["x"]["state"] == "published" and jobs["facebook"]["state"] == "published"
    assert jobs["instagram"]["state"] == "failed" and jobs["instagram"]["error_code"] == "PERMISSION_DENIED"
    ig = next(a for a in admin.get("/social-accounts").json() if a["platform"] == "instagram")
    assert ig["status"] == "auth_error"
    assert not any(t in json.dumps(jobs) for t in TOKENS)


def test_expired_token_stops_the_account(admin, editor, reviewer, publisher, live_meta):
    routes, _, accts = live_meta
    routes[("POST", f"/{V}/{PAGE}/photos")] = graph_err(
        190, 463, "Error validating access token: Session has expired on Monday")
    rev = approved_revision(admin, editor, reviewer, platforms=("facebook",))
    job = _jobs(publisher, publish(publisher, rev["id"], [accts["facebook"]["id"]]))["facebook"]
    assert job["state"] == "failed" and job["error_code"] == "TOKEN_EXPIRED"
    fb = next(a for a in admin.get("/social-accounts").json() if a["platform"] == "facebook")
    assert fb["status"] == "auth_error"


def test_duplicate_publishing_is_prevented(admin, editor, reviewer, publisher, live_meta):
    _, calls, accts = live_meta
    rev = approved_revision(admin, editor, reviewer, platforms=("facebook", "instagram"))
    ids = [accts["facebook"]["id"], accts["instagram"]["id"]]
    assert publish(publisher, rev["id"], ids, key="k-1").status_code == 202
    again = publish(publisher, rev["id"], ids, key="k-1")  # same key: same answer, no new jobs
    assert again.status_code == 202
    other = publish(publisher, rev["id"], ids, key="k-2")  # new key, same revision + accounts
    assert other.status_code == 409 and other.json()["error"]["code"] == "ALREADY_SCHEDULED"
    assert len(_posts(calls)) == 2


def test_timeout_after_send_is_reconciled_not_reposted(admin, editor, reviewer, publisher, live_meta):
    routes, calls, accts = live_meta

    def timeout(_req):
        raise httpx.ReadTimeout("no answer")

    routes[("POST", f"/{V}/{PAGE}/photos")] = timeout
    rev = approved_revision(admin, editor, reviewer, platforms=("facebook",))
    job = _jobs(publisher, publish(publisher, rev["id"], [accts["facebook"]["id"]]))["facebook"]
    assert job["state"] == "unknown"
    r = publisher.post(f"/publish-jobs/{job['id']}/retry")
    assert r.status_code == 409 and r.json()["error"]["code"] == "RECONCILE_REQUIRED"
    caption = next(v["caption"] for v in rev["variants"] if v["platform"] == "facebook")
    routes[("GET", f"/{V}/{PAGE}/feed")] = httpx.Response(200, json={"data": [
        {"id": f"{PAGE}_77", "message": caption, "permalink_url": "https://facebook.com/77"}]})
    r = publisher.post(f"/publish-jobs/{job['id']}/reconcile", {})
    assert r.status_code == 200 and r.json()["resolved"] and r.json()["remote_post_id"] == f"{PAGE}_77"
    assert len(_posts(calls)) == 1  # the post was sent once and never again
    with SessionLocal() as db:
        assert db.get(PublishJob, __import__("uuid").UUID(job["id"])).state == "published"


def test_dry_run_sends_nothing(admin, editor, reviewer, meta_env):
    _, calls, _ = meta_env
    rev = approved_revision(admin, editor, reviewer, platforms=("facebook", "instagram"))
    with SessionLocal() as db:
        out = meta_integration.dry_run(db, __import__("uuid").UUID(rev["id"]))
    fb, ig = out["platforms"]["facebook"], out["platforms"]["instagram"]
    assert out["approved"] and fb["would_publish"], fb["blockers"]
    assert fb["requests_that_would_be_sent"][0]["endpoint"].endswith(f"/{PAGE}/photos")
    assert ig["media"][0]["format"].startswith("PNG converted to JPEG")
    assert [r["endpoint"].rsplit("/", 1)[-1] for r in ig["requests_that_would_be_sent"]][-1] == "media_publish"
    assert {c.method for c in calls} == {"GET"}  # only read-only checks reached Meta
    with SessionLocal() as db:
        assert db.scalar(select(PublishJob.id)) is None  # no delivery was created


# --- Cloudinary as Instagram's public image host -----------------------------------------

@pytest.fixture
def fake_cloudinary(graph, monkeypatch):
    """Cloudinary answers on the same fake transport as the Graph API (httpx.Client is shared)."""
    routes, _ = graph
    monkeypatch.setattr(settings, "cloudinary_cloud_name", "demo-cloud")
    monkeypatch.setattr(settings, "cloudinary_api_key", "1234")
    monkeypatch.setattr(settings, "cloudinary_api_secret", "cloud-secret")
    monkeypatch.setattr(settings, "cloudinary_folder", "sportflux")
    uploads: list[httpx.Request] = []

    def upload(req: httpx.Request) -> httpx.Response:
        uploads.append(req)
        return httpx.Response(200, json={"secure_url": "https://res.cloudinary.com/demo-cloud/image/upload/c.jpg"})

    routes[("POST", "/v1_1/demo-cloud/image/upload")] = upload
    routes[("GET", "/v1_1/demo-cloud/usage")] = httpx.Response(200, json={"plan": "Free"})
    return uploads


def test_cloudinary_upload_is_signed_and_idempotent(fake_cloudinary):
    import hashlib

    from app.storage import cloudinary

    url = cloudinary.upload("renders/a.png.jpg", b"\xff\xd8jpeg", "image/jpeg")
    assert url.startswith("https://res.cloudinary.com/")
    req = fake_cloudinary[0]
    assert req.url.path == "/v1_1/demo-cloud/image/upload"
    body = req.content.decode(errors="ignore")
    fields = dict(re_pairs(body))
    signed = {k: fields[k] for k in ("folder", "overwrite", "public_id", "timestamp")}
    expect = hashlib.sha1(("&".join(f"{k}={signed[k]}" for k in sorted(signed)) + "cloud-secret").encode()).hexdigest()
    assert fields["signature"] == expect and fields["overwrite"] == "false"
    assert "cloud-secret" not in body  # the secret only signs; it is never sent
    cloudinary.upload("renders/a.png.jpg", b"x", "image/jpeg")
    assert dict(re_pairs(fake_cloudinary[1].content.decode(errors="ignore")))["public_id"] == fields["public_id"]


def re_pairs(multipart: str):
    import re

    return re.findall(r'name="([^"]+)"\r\n\r\n([^\r]*)\r\n', multipart)


def test_instagram_publishes_via_cloudinary_url(admin, editor, reviewer, publisher, meta_env, fake_cloudinary,
                                                monkeypatch):
    routes, calls, _ = meta_env
    monkeypatch.setattr(settings, "publish_live_platforms", ["facebook", "instagram"])
    accts = {a["platform"]: a for a in admin.post("/integrations/meta/connect").json()["accounts"]}
    _ig_happy(routes)
    routes[("POST", f"/{V}/{PAGE}/photos")] = httpx.Response(200, json={"id": "ph1", "post_id": f"{PAGE}_9"})
    rev = approved_revision(admin, editor, reviewer, platforms=("facebook", "instagram"))
    jobs = _jobs(publisher, publish(publisher, rev["id"], [accts["facebook"]["id"], accts["instagram"]["id"]]))
    assert jobs["instagram"]["state"] == "published", jobs["instagram"]["safe_error"]
    assert jobs["facebook"]["state"] == "published", jobs["facebook"]["safe_error"]
    create = next(c for c in calls if c.url.path.endswith(f"/{IG}/media"))
    assert _form(create)["image_url"] == "https://res.cloudinary.com/demo-cloud/image/upload/c.jpg"
    assert len(fake_cloudinary) == 1  # only Instagram needed the public copy; Facebook uploaded bytes
    photos = next(c for c in calls if c.url.path.endswith("/photos"))
    assert b'name="source"' in photos.content


def test_cloudinary_failure_defers_without_posting(admin, editor, reviewer, publisher, meta_env, fake_cloudinary,
                                                  monkeypatch):
    from app.storage import cloudinary

    routes, calls, _ = meta_env
    monkeypatch.setattr(settings, "publish_live_platforms", ["instagram"])
    accts = {a["platform"]: a for a in admin.post("/integrations/meta/connect").json()["accounts"]}

    def down(*a, **k):
        raise ProviderError(base.ERROR_TRANSIENT, "MEDIA_HOST_UNREACHABLE", "Cloudinary could not be reached")

    monkeypatch.setattr(cloudinary, "upload", down)
    rev = approved_revision(admin, editor, reviewer, platforms=("instagram",))
    job = _jobs(publisher, publish(publisher, rev["id"], [accts["instagram"]["id"]]))["instagram"]
    assert job["state"] == "scheduled" and job["error_code"] == "MEDIA_HOST_UNREACHABLE"
    assert not _posts(calls) and not any(c.url.path.endswith(f"/{IG}/media") for c in calls)


def test_cloudinary_ping_is_read_only(fake_cloudinary, graph):
    from app.storage import cloudinary

    _, calls = graph
    assert cloudinary.ping()["ok"] and [c.method for c in calls] == ["GET"] and not fake_cloudinary
