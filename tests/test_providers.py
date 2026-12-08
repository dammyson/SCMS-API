"""Contract tests for real adapters against a mocked HTTP transport (no network)."""

import json
from datetime import UTC, datetime

import httpx
import pytest

from app.providers import base, meta, x
from app.providers.base import AccountCreds, MediaRef, ProviderError, PublishRequest


@pytest.fixture
def transport(monkeypatch):
    calls = []
    routes = {}

    def handler(request: httpx.Request):
        calls.append(request)
        key = (request.method, request.url.path)
        fn = routes.get(key)
        if fn is None:
            return httpx.Response(404, json={"error": "no route"})
        return fn(request)

    real_client = httpx.Client

    def fake_client(*a, **kw):
        kw.pop("transport", None)
        return real_client(*a, transport=httpx.MockTransport(handler), **kw)

    monkeypatch.setattr(x.httpx, "Client", fake_client)
    monkeypatch.setattr(meta.httpx, "Client", fake_client)
    return routes, calls


def _req(caption="FT: North City 2–1 East United.", media=0):
    return PublishRequest(caption=caption, idempotency_key="k", media=[
        MediaRef(url="https://cdn.example.com/a.png?sig=1", mime="image/png", alt_text="score graphic",
                 load_bytes=lambda: b"\x89PNG....") for _ in range(media)])


def test_x_text_and_image_post(transport):
    routes, calls = transport
    routes[("POST", "/2/media/upload")] = lambda r: httpx.Response(200, json={"data": {"id": "m1"}})
    routes[("POST", "/2/media/metadata")] = lambda r: httpx.Response(200, json={})
    routes[("POST", "/2/tweets")] = lambda r: httpx.Response(201, json={"data": {"id": "t9", "text": "x"}})
    progress = {}
    res = x.XAdapter("https://api.x.com", "cid", None).publish(
        AccountCreds("u1", "tok"), _req(media=1), lambda **k: progress.update(k))
    assert res.remote_post_id == "t9" and res.media_ids == ["m1"] and progress["media_ids"] == ["m1"]
    tweet = json.loads(calls[-1].content)
    assert tweet == {"text": "FT: North City 2–1 East United.", "media": {"media_ids": ["m1"]}}
    assert calls[-1].headers["authorization"] == "Bearer tok"


def test_x_timeout_on_create_is_unknown(transport):
    routes, _ = transport

    def boom(r):
        raise httpx.ReadTimeout("slow", request=r)

    routes[("POST", "/2/tweets")] = boom
    with pytest.raises(ProviderError) as e:
        x.XAdapter("https://api.x.com", "cid", None).publish(AccountCreds("u1", "tok"), _req(), lambda **k: None)
    assert e.value.kind == base.ERROR_UNKNOWN


def test_x_rate_limit_is_transient_with_retry_after(transport):
    routes, _ = transport
    routes[("POST", "/2/tweets")] = lambda r: httpx.Response(429, headers={"retry-after": "42"})
    with pytest.raises(ProviderError) as e:
        x.XAdapter("https://api.x.com", "cid", None).publish(AccountCreds("u1", "tok"), _req(), lambda **k: None)
    assert e.value.kind == base.ERROR_TRANSIENT and e.value.retry_after == 42


def test_x_pkce_authorize_url():
    url = x.XAdapter("https://api.x.com", "cid", None).authorize_url(state="s", redirect_uri="https://a/cb",
                                                                     code_challenge="ch")
    assert "code_challenge_method=S256" in url and "tweet.write" in url and "offline.access" in url


def test_instagram_container_then_publish(transport):
    routes, calls = transport
    routes[("POST", "/v24.0/ig1/media")] = lambda r: httpx.Response(200, json={"id": "c1"})
    routes[("GET", "/v24.0/c1")] = lambda r: httpx.Response(200, json={"status_code": "FINISHED"})
    routes[("POST", "/v24.0/ig1/media_publish")] = lambda r: httpx.Response(200, json={"id": "media9"})
    routes[("GET", "/v24.0/media9")] = lambda r: httpx.Response(200, json={"permalink": "https://ig/p/1"})
    progress = {}
    req = _req(media=1)
    req.media[0].mime = "image/jpeg"  # Instagram's publishing API accepts JPEG only
    res = meta.InstagramAdapter("v24.0", "app", "sec", poll_seconds=0).publish(
        AccountCreds("ig1", "tok"), req, lambda **k: progress.update(k))
    assert res.remote_post_id == "media9" and res.container_id == "c1" and progress["container_id"] == "c1"
    create = dict(httpx.QueryParams(calls[0].content.decode()))
    assert create["image_url"].startswith("https://cdn.example.com") and create["caption"].startswith("FT:")
    assert dict(httpx.QueryParams(calls[2].content.decode()))["creation_id"] == "c1"


def test_instagram_requires_image(transport):
    with pytest.raises(ProviderError) as e:
        meta.InstagramAdapter("v24.0", "app", "sec").publish(AccountCreds("ig1", "tok"), _req(), lambda **k: None)
    assert e.value.kind == base.ERROR_PERMANENT


def test_facebook_text_and_photo(transport):
    routes, calls = transport
    routes[("POST", "/v24.0/page1/feed")] = lambda r: httpx.Response(200, json={"id": "page1_1"})
    routes[("POST", "/v24.0/page1/photos")] = lambda r: httpx.Response(200, json={"id": "ph1", "post_id": "page1_2"})
    a = meta.FacebookPageAdapter("v24.0", "app", "sec")
    assert a.publish(AccountCreds("page1", "tok"), _req(), lambda **k: None).remote_post_id == "page1_1"
    res = a.publish(AccountCreds("page1", "tok"), _req(media=1), lambda **k: None)
    assert res.remote_post_id == "page1_2" and res.media_ids == ["ph1"]
    assert dict(httpx.QueryParams(calls[-1].content.decode()))["message"].startswith("FT:")


def test_facebook_reconcile_matches_message(transport):
    routes, _ = transport
    routes[("GET", "/v24.0/page1/feed")] = lambda r: httpx.Response(200, json={"data": [
        {"id": "page1_7", "message": "FT: North City 2–1 East United.", "permalink_url": "https://fb/7"}]})
    res = meta.FacebookPageAdapter("v24.0", "app", "sec").reconcile(
        AccountCreds("page1", "tok"), caption="FT: North City 2–1 East United.", since=datetime.now(UTC))
    assert res.found and res.remote_post_id == "page1_7"
