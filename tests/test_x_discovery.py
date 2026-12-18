"""X discovery against a fake X API (httpx MockTransport): nothing here ever contacts X."""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from sqlalchemy import select

from app.config import settings
from app.db import SessionLocal
from app.ingest import x_api
from app.models import AuditEvent, Draft, PublishJob, Source, SourceItem, XAccount, XApiCall, XPost
from app.models.base import utcnow
from app.workers.registry import execute
from tests.helpers import connect, football_id


class FakeX:
    """Just enough of /2/users/by and /2/tweets/search/recent."""

    def __init__(self):
        self.users = {}  # lower username -> user
        self.suspended: set[str] = set()
        self.posts: dict[str, list[dict]] = {}  # lower username -> tweets (any order)
        self.media: dict[str, dict] = {}
        self.requests: list[httpx.Request] = []
        self.fail_next: tuple[int, dict] | None = None

    def user(self, username, uid, protected=False, verified_type="business"):
        self.users[username.lower()] = {"id": uid, "username": username, "name": username.title(),
                                        "protected": protected, "verified_type": verified_type}

    def post(self, username, pid, text, likes=0, media=None, minutes_ago=5):
        u = self.users[username.lower()]
        t = {"id": str(pid), "text": text, "author_id": u["id"], "lang": "en",
             "created_at": (utcnow() - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
             "public_metrics": {"like_count": likes, "retweet_count": 2, "reply_count": 1, "quote_count": 0,
                                "bookmark_count": 0, "impression_count": 100}}
        if media:
            t["attachments"] = {"media_keys": [m["media_key"] for m in media]}
            for m in media:
                self.media[m["media_key"]] = m
        self.posts.setdefault(username.lower(), []).append(t)

    def searches(self) -> list[dict]:
        return [{k: v[0] for k, v in parse_qs(urlsplit(str(r.url)).query).items()}
                for r in self.requests if r.url.path.endswith("/tweets/search/recent")]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.headers["authorization"] == "Bearer test-bearer"
        if self.fail_next:
            status, headers = self.fail_next
            self.fail_next = None
            return httpx.Response(status, json={"title": "Too Many Requests", "detail": "Too Many Requests"},
                                  headers=headers)
        q = {k: v[0] for k, v in parse_qs(urlsplit(str(request.url)).query).items()}
        if request.url.path.endswith("/users/by"):
            data, errors = [], []
            for name in q["usernames"].split(","):
                if name.lower() in self.suspended:
                    errors.append({"value": name, "detail": f"User has been suspended: [{name}].",
                                   "title": "Forbidden"})
                elif name.lower() in self.users:
                    data.append(self.users[name.lower()])
                else:
                    errors.append({"value": name, "detail": f"Could not find user with usernames: [{name}].",
                                   "title": "Not Found Error"})
            return httpx.Response(200, json={"data": data, **({"errors": errors} if errors else {})},
                                  headers={"x-rate-limit-remaining": "99", "x-rate-limit-reset": "1999999999"})
        name = q["query"].split()[0].removeprefix("from:").lower()
        tweets = sorted(self.posts.get(name, []), key=lambda t: int(t["id"]), reverse=True)
        if q.get("since_id"):
            tweets = [t for t in tweets if int(t["id"]) > int(q["since_id"])]
        page = tweets[: int(q["max_results"])]
        keys = {k for t in page for k in (t.get("attachments") or {}).get("media_keys", [])}
        body = {"meta": {"result_count": len(page), **({"newest_id": page[0]["id"]} if page else {})},
                "includes": {"users": [self.users[name]], "media": [self.media[k] for k in keys]}}
        if page:
            body["data"] = page
        return httpx.Response(200, json=body, headers={"x-rate-limit-remaining": "450",
                                                       "x-rate-limit-reset": "1999999999"})


@pytest.fixture
def fake_x(monkeypatch):
    fake = FakeX()
    monkeypatch.setenv("X_TEST_BEARER", "test-bearer")
    monkeypatch.setattr(settings, "x_bearer_token_ref", "env:X_TEST_BEARER")
    monkeypatch.setattr(x_api, "_client", lambda: httpx.Client(transport=httpx.MockTransport(fake)))
    return fake


def add(admin, username, **over):
    r = admin.post("/x/accounts", {"username": username, "sport_id": football_id(), **over})
    assert r.status_code == 201, r.text
    return r.json()


def verified_and_enabled(admin, fake, *names):
    accts = [add(admin, n) for n in names]
    for i, n in enumerate(names):
        fake.user(n, str(1000 + i))
    r = admin.post("/x/accounts/verify", {})
    assert r.status_code == 200, r.text
    out = []
    for a in accts:
        a = admin.get(f"/x/accounts/{a['id']}").json()
        r = admin.patch(f"/x/accounts/{a['id']}", {"expected_version": a["version"], "enabled": True})
        assert r.status_code == 200, r.text
        out.append(r.json())
    return out


def run(admin, **body) -> dict:
    r = admin.post("/x/discovery/run", body)
    assert r.status_code == 202, r.text
    job = admin.get(f"/jobs/{r.json()['job_id']}").json()
    assert job["state"] == "succeeded", job
    return job


def posts() -> list[XPost]:
    with SessionLocal() as db:
        return list(db.scalars(select(XPost).order_by(XPost.post_id)))


# --- accounts ------------------------------------------------------------------------------------

def test_accounts_start_disabled_and_need_verifying(admin):
    a = add(admin, "@FabrizioRomano", notes="transfers")
    assert a["username"] == "FabrizioRomano" and a["status"] == "pending" and not a["enabled"]
    assert a["tier"] == 3 and a["profile_url"] == "https://x.com/FabrizioRomano"
    assert admin.post("/x/accounts", {"username": "fabrizioromano"}).json()["error"]["code"] == "X_ACCOUNT_EXISTS"
    assert admin.post("/x/accounts", {"username": "not a name!"}).status_code == 422
    r = admin.patch(f"/x/accounts/{a['id']}", {"expected_version": a["version"], "enabled": True})
    assert r.status_code == 409 and r.json()["error"]["code"] == "X_ACCOUNT_NOT_VERIFIED"
    r = admin.patch(f"/x/accounts/{a['id']}", {"expected_version": a["version"], "tier": 2, "notes": "x"})
    assert r.status_code == 200 and r.json()["tier"] == 2
    with SessionLocal() as db:
        src = db.get(Source, uuid.UUID(r.json()["source_id"]))
        assert src.kind == "x" and src.tier == 2 and not src.enabled
        assert src.rights_policy["attribution"] == "Source: @FabrizioRomano on X"
    assert admin.client.delete(f"/api/v1/x/accounts/{a['id']}", headers=admin.headers).status_code == 204
    assert admin.get("/x/accounts").json() == []


def test_starter_accounts(admin):
    r = admin.post("/x/accounts/defaults")
    assert r.status_code == 200
    assert {a["username"] for a in r.json()} == {"espn", "SkySportsNews", "FabrizioRomano", "BleacherReport",
                                                "SportsCenter", "NBA", "NFL", "ChampionsLeague"}
    assert all(a["status"] == "pending" and not a["enabled"] for a in r.json())
    assert len(admin.post("/x/accounts/defaults").json()) == 8  # idempotent


def test_verification_outcomes(admin, fake_x):
    for n in ("NBA", "Gone", "Banned", "Private"):
        add(admin, n)
    fake_x.user("NBA", "19923144")
    fake_x.user("Private", "5", protected=True)
    fake_x.suspended.add("banned")
    r = admin.post("/x/accounts/verify", {})
    assert r.status_code == 200, r.text
    assert {x["username"]: x["status"] for x in r.json()} == {
        "NBA": "verified", "Gone": "not_found", "Banned": "suspended", "Private": "protected"}
    nba = next(a for a in admin.get("/x/accounts").json() if a["username"] == "NBA")
    assert nba["x_user_id"] == "19923144" and nba["verified_type"] == "business"
    private = next(a for a in admin.get("/x/accounts").json() if a["username"] == "Private")
    r = admin.patch(f"/x/accounts/{private['id']}", {"expected_version": private["version"], "enabled": True})
    assert r.json()["error"]["code"] == "X_ACCOUNT_NOT_VERIFIED"
    with SessionLocal() as db:  # one lookup for all four, billed as user reads
        call = db.scalar(select(XApiCall))
        assert call.endpoint == "users/by" and call.users_read == 2
        assert call.estimated_cost_usd == pytest.approx(2 * settings.x_cost_per_user_read_usd)


def test_verification_needs_a_token(admin, monkeypatch):
    monkeypatch.setattr(settings, "x_bearer_token_ref", "env:X_TOKEN_NOT_SET")
    add(admin, "NBA")
    r = admin.post("/x/accounts/verify", {})
    assert r.status_code == 409 and r.json()["error"]["code"] == "X_TOKEN_MISSING"


# --- collection ----------------------------------------------------------------------------------

def test_collects_new_posts_once_with_details(admin, fake_x):
    (acct,) = verified_and_enabled(admin, fake_x, "FabrizioRomano")
    photo = {"media_key": "3_1", "type": "photo", "url": "https://pbs.twimg.com/media/a.jpg", "width": 1200,
             "height": 675}
    fake_x.post("FabrizioRomano", 101, "Here we go! Mensah joins Riverside Rovers https://t.co/abc", likes=5000,
                media=[photo])
    fake_x.post("FabrizioRomano", 102, "Medical tests booked for Mensah", likes=900)
    job = run(admin)
    assert job["result"]["new_posts"] == 2
    p = {x.post_id: x for x in posts()}
    first = p["101"]
    assert first.author_username == "FabrizioRomano" and first.author_id == "1000"
    assert first.url == "https://x.com/FabrizioRomano/status/101"
    assert first.text.startswith("Here we go!") and first.published_at and first.discovered_at
    assert first.media == [photo] and first.has_media
    assert first.metrics["like_count"] == 5000 and first.metrics["repost_count"] == 2
    with SessionLocal() as db:
        item = db.get(SourceItem, first.source_item_id)
        assert item.external_id == "x:101" and "t.co" not in item.headline
        assert item.rights["attribution"] == "Source: @FabrizioRomano on X"
        assert "media" not in item.meta  # media references stay out of the pipeline
        assert db.get(XAccount, first.account_id).since_id == "102"
    # the first collection looks back a few hours; the next asks only for newer posts
    assert "start_time" in fake_x.searches()[0] and "since_id" not in fake_x.searches()[0]
    fake_x.post("FabrizioRomano", 103, "Contract until 2030 for Mensah")
    job = run(admin)
    assert job["result"]["new_posts"] == 1
    assert fake_x.searches()[-1]["since_id"] == "102"
    assert [x.post_id for x in posts()] == ["101", "102", "103"]
    # nothing new: no duplicates
    assert run(admin)["result"]["new_posts"] == 0
    assert len(posts()) == 3
    status = admin.get("/x/discovery/status").json()
    assert status["usage"]["today"]["posts_read"] == 3
    assert status["budget"]["spent_today_usd"] == pytest.approx(
        3 * settings.x_cost_per_post_read_usd + settings.x_cost_per_user_read_usd, abs=1e-4)
    assert status["posts"]["total"] == 3 and status["accounts"]["enabled"] == 1
    assert admin.get(f"/x/accounts/{acct['id']}").json()["posts"] == 3


def test_post_filters(admin, fake_x):
    verified_and_enabled(admin, fake_x, "NBA", "NFL")
    fake_x.post("NBA", 201, "Lakers win in overtime", likes=10,
                media=[{"media_key": "7_1", "type": "video", "preview_image_url": "https://pbs.twimg.com/v.jpg"}])
    fake_x.post("NFL", 202, "Chiefs clinch the division", likes=500)
    run(admin)
    assert [p["post_id"] for p in admin.get("/x/posts", params={"username": "@nfl"}).json()["items"]] == ["202"]
    assert [p["post_id"] for p in admin.get("/x/posts", params={"q": "lakers"}).json()["items"]] == ["201"]
    assert [p["post_id"] for p in admin.get("/x/posts", params={"min_likes": 100}).json()["items"]] == ["202"]
    assert [p["post_id"] for p in admin.get("/x/posts", params={"has_media": True}).json()["items"]] == ["201"]
    assert [p["post_id"] for p in admin.get("/x/posts", params={"media_type": "video"}).json()["items"]] == ["201"]
    later = (utcnow() + timedelta(hours=1)).isoformat()
    assert admin.get("/x/posts", params={"published_after": later}).json()["items"] == []
    page = admin.get("/x/posts", params={"limit": 1}).json()
    assert len(page["items"]) == 1 and page["next_cursor"]
    one = admin.get(f"/x/posts/{page['items'][0]['id']}").json()
    assert one["story_id"] and one["source_item_id"]


def test_rate_limit_pauses_until_reset(admin, fake_x):
    verified_and_enabled(admin, fake_x, "NBA")
    reset = int((utcnow() + timedelta(minutes=10)).timestamp())
    fake_x.fail_next = (429, {"x-rate-limit-remaining": "0", "x-rate-limit-reset": str(reset)})
    job = run(admin)
    assert "Rate limited" in job["result"]["stopped"]
    before = len(fake_x.requests)
    assert "paused until" in run(admin)["result"]["skipped"]
    assert len(fake_x.requests) == before  # no call while paused
    status = admin.get("/x/discovery/status").json()
    assert status["monitoring"]["pause_reason"] == "rate limited by X"
    assert status["recent_errors"][0]["status"] == 429
    assert status["usage"]["today"]["errors"] == 1


def test_daily_budget_stops_calls(admin, fake_x, monkeypatch):
    verified_and_enabled(admin, fake_x, "NBA")
    fake_x.post("NBA", 301, "Celtics beat Knicks")
    # 10 posts a request at the default price needs $0.05 of headroom
    monkeypatch.setattr(settings, "x_discovery_daily_budget_usd", settings.x_cost_per_user_read_usd + 0.01)
    before = len(fake_x.requests)
    job = run(admin)
    assert job["result"]["results"][0]["note"] == "daily budget reached"
    assert len(fake_x.requests) == before and posts() == []
    with SessionLocal() as db:
        assert db.scalar(select(XAccount)).since_id is None  # nothing was collected, nothing skipped


def test_monitoring_is_off_until_switched_on(admin, fake_x, editor):
    verified_and_enabled(admin, fake_x, "NBA")
    fake_x.post("NBA", 401, "Thunder extend win streak")
    assert admin.get("/x/discovery/monitoring").json()["enabled"] is False
    execute("periodic.x_discovery", {})
    assert fake_x.searches() == [] and posts() == []

    assert editor.post("/x/discovery/monitoring", {"enabled": True}).status_code == 403
    r = admin.post("/x/discovery/monitoring", {"enabled": True, "interval_minutes": 15, "reason": "go"})
    assert r.status_code == 200 and r.json()["enabled"] and r.json()["interval_minutes"] == 15
    execute("periodic.x_discovery", {})
    assert len(posts()) == 1
    execute("periodic.x_discovery", {})  # within the interval: no second call
    assert len(fake_x.searches()) == 1
    with SessionLocal() as db:
        from app.core.flags import get_flag, set_flag

        v = get_flag(db, "x_discovery")
        v["last_scheduled_run_at"] = (datetime.now(UTC) - timedelta(minutes=16)).isoformat()
        set_flag(db, "x_discovery", v)
        db.commit()
    execute("periodic.x_discovery", {})
    assert len(fake_x.searches()) == 2

    admin.post("/x/discovery/monitoring", {"enabled": False})
    execute("periodic.x_discovery", {})
    assert len(fake_x.searches()) == 2
    assert {"x_discovery.monitoring_enabled", "x_discovery.monitoring_disabled"} <= _actions()


def test_monitoring_needs_a_token(admin, monkeypatch):
    monkeypatch.setattr(settings, "x_bearer_token_ref", "env:X_TOKEN_NOT_SET")
    r = admin.post("/x/discovery/monitoring", {"enabled": True})
    assert r.status_code == 409 and r.json()["error"]["code"] == "X_TOKEN_MISSING"


def test_permissions(admin, editor, fake_x):
    assert editor.get("/x/accounts").status_code == 200
    assert editor.get("/x/discovery/status").status_code == 200
    assert editor.post("/x/accounts", {"username": "NBA"}).status_code == 403
    assert editor.post("/x/discovery/run", {}).status_code == 403


def _actions() -> set[str]:
    with SessionLocal() as db:
        return set(db.scalars(select(AuditEvent.action)))


# --- into the editorial pipeline -----------------------------------------------------------------

def test_corroborated_story_is_drafted_but_never_auto_published(admin, fake_x, monkeypatch):
    monkeypatch.setattr(settings, "automation_auto_publish_enabled", True)
    for p in ("x", "facebook"):
        connect(admin, p)
    assert admin.post("/automation/autopost", {"enabled": True}).status_code == 200
    r = admin.post("/automation-rules", {"name": "news auto", "category": "news", "sport_id": football_id(),
                                         "mode": "auto_publish", "enabled": True, "platforms": ["x", "facebook"],
                                         "quotas": {"hold_minutes": 0}})
    assert r.status_code == 201, r.text
    verified_and_enabled(admin, fake_x, "espn", "SkySportsNews")

    # one account alone isn't enough to write from
    fake_x.post("espn", 501, "North City 2-1 East United")
    run(admin)
    with SessionLocal() as db:
        assert db.scalar(select(Draft)) is None

    # a second, independent account reporting the same result verifies it
    fake_x.post("SkySportsNews", 601, "Full time: North City 2-1 East United")
    run(admin)
    with SessionLocal() as db:
        draft = db.scalar(select(Draft).where(Draft.automation_rule_id.is_not(None)))
        assert draft, "verified X story should be drafted for review"
        rev = draft.revisions[-1]
        assert rev.state == "in_review" and rev.author_id is None
        assert db.scalar(select(PublishJob)) is None  # never published automatically
        held = db.scalar(select(AuditEvent).where(AuditEvent.action == "automation.queued_for_review"))
        assert held.summary["reason"] == "story includes posts discovered on X"
        # original wording from the verified facts, with the sources credited
        assert all("Source: @" in (v.attribution or "") for v in rev.variants)


def test_retention_clears_post_text(admin, fake_x):
    verified_and_enabled(admin, fake_x, "NBA")
    fake_x.post("NBA", 701, "Warriors sign a two-way contract",
                media=[{"media_key": "3_9", "type": "photo", "url": "https://pbs.twimg.com/m.jpg"}])
    run(admin)
    with SessionLocal() as db:
        p = db.scalar(select(XPost))
        p.retention_until = utcnow() - timedelta(minutes=1)
        db.commit()
    execute("periodic.retention", {})
    (p,) = posts()
    assert p.purged and p.text is None and p.media == [] and p.url.endswith("/701")


def test_generic_sync_leaves_x_sources_alone(admin, fake_x):
    (acct,) = verified_and_enabled(admin, fake_x, "NBA")
    r = admin.post(f"/sources/{acct['source_id']}/test")
    assert r.json()["ok"] is True
    from app.services.ingestion import sources_due

    with SessionLocal() as db:
        assert all(s.kind != "x" for s in sources_due(db))
    assert os.environ.get("X_TEST_BEARER") == "test-bearer"


def test_sync_now_on_an_x_source_verifies_then_collects(admin, fake_x):
    gone = add(admin, "Gone")
    r = admin.post(f"/sources/{gone['source_id']}/sync")
    assert r.status_code == 409 and r.json()["error"]["code"] == "X_ACCOUNT_NOT_VERIFIED"
    assert "Could not find" in r.json()["error"]["message"]
    assert admin.get(f"/x/accounts/{gone['id']}").json()["status"] == "not_found"

    a = add(admin, "NBA")
    fake_x.user("NBA", "1")
    fake_x.post("NBA", 801, "Nuggets beat Suns")
    r = admin.post(f"/sources/{a['source_id']}/sync")
    assert r.status_code == 202, r.text
    assert admin.get(f"/jobs/{r.json()['job_id']}").json()["result"]["new_posts"] == 1
    a = admin.get(f"/x/accounts/{a['id']}").json()
    assert a["status"] == "verified" and a["enabled"] is False  # automated polling is still a separate choice
    # verified accounts aren't looked up again
    lookups = [q for q in fake_x.requests if q.url.path.endswith("/users/by")]
    admin.post(f"/sources/{a['source_id']}/sync")
    assert len([q for q in fake_x.requests if q.url.path.endswith("/users/by")]) == len(lookups)
    # a general run still only covers enabled accounts
    assert run(admin)["result"]["accounts"] == 0
