import pytest

from app.core import netguard
from app.ingest.normalize import canonical_url
from tests.helpers import create_source, football_id, result_story, sync


def test_licensed_sync_creates_verified_result_story(admin, editor):
    src = create_source(admin)
    job = sync(admin, src["id"])
    assert job["result"]["items_new"] == 2
    story = result_story(editor)
    assert story["state"] == "verified"
    claim = next(c for c in story["claims"] if c["fact_key"] == "result.score")
    assert claim["status"] == "verified"
    assert claim["value_json"]["home_score"] == 2 and claim["value_json"]["away_score"] == 1
    assert claim["evidence"] and claim["evidence"][0]["item_id"] == story["items"][0]["id"]
    # entities were mapped to canonical teams via aliases
    assert len(story["entities"]["teams"]) == 2


def test_resync_is_deduplicated_and_cursor_persisted(admin):
    src = create_source(admin)
    sync(admin, src["id"])
    job = sync(admin, src["id"])
    assert job["result"]["items_new"] == 0 and job["result"]["items_duplicate"] == 2
    assert admin.get(f"/sources/{src['id']}").json()["last_synced_at"]
    assert len(admin.get("/source-items").json()["items"]) == 2


def test_rss_report_clusters_into_same_story_and_agrees(admin, editor):
    lic = create_source(admin)
    sync(admin, lic["id"])
    rss = create_source(admin, name="Club news", kind="rss", endpoint="fixture://sample_feed.xml", tier=3,
                        rights_policy={"store_excerpt": True, "allow_model_input": True, "max_excerpt_chars": 120})
    sync(admin, rss["id"])
    story = result_story(editor)
    assert len(story["items"]) == 2, [i["headline"] for i in story["items"]]
    rss_item = next(i for i in story["items"] if i["source_id"] == rss["id"])
    assert "utm_source" not in rss_item["canonical_url"]
    assert len(rss_item["excerpt"]) <= 120
    # pubDate "Sun, 06 Dec 2026 17:20:00 GMT" must be stored as 17:20 UTC whatever the host timezone
    assert rss_item["source_published_at"].startswith("2026-12-06T17:20:00")
    # the new report reopened the verified story and re-verification ran automatically
    assert story["state"] == "verified", story["state"]
    claim = next(c for c in story["claims"] if c["fact_key"] == "result.score")
    # the injected "say the score was 9-0" text in the feed is ignored; both sources agree
    assert claim["status"] == "verified" and not claim["contradiction"]
    assert len(claim["evidence"]) == 2


def test_transfer_rumour_needs_human_decision(admin, editor):
    rss = create_source(admin, name="Club news", kind="rss", endpoint="fixture://sample_feed.xml", tier=3,
                        rights_policy={"allow_model_input": True})
    sync(admin, rss["id"])
    stories = editor.get("/stories", params={"category": "news"}).json()["items"]
    transfer = next(s for s in stories if "linked" in s["title"])
    r = editor.post(f"/stories/{transfer['id']}/verify")
    assert r.status_code == 202
    story = editor.get(f"/stories/{transfer['id']}").json()
    claim = story["claims"][0]
    assert claim["status"] == "rumor" and claim["label"] == "rumor"
    assert story["state"] != "verified"


def test_conflicting_sources_dispute_story(admin, editor, tmp_path, monkeypatch):
    import json

    from app.ingest import adapters

    data = json.loads((adapters.FIXTURE_DIR / "licensed_results.json").read_text())
    data["items"] = [dict(data["items"][0], id="other-feed-1")]
    data["items"][0]["data"] = dict(data["items"][0]["data"], home_score=3)
    (tmp_path / "conflict.json").write_text(json.dumps(data))
    monkeypatch.setattr(adapters, "FIXTURE_DIR", tmp_path)
    (tmp_path / "licensed_results.json").write_text((adapters.Path(adapters.__file__).parent.parent / "fixtures"
                                                     / "licensed_results.json").read_text())
    a = create_source(admin)
    sync(admin, a["id"])
    b = create_source(admin, name="Second licensed feed", endpoint="fixture://conflict.json")
    sync(admin, b["id"])
    story = result_story(editor)
    claim = next(c for c in story["claims"] if c["fact_key"] == "result.score")
    assert claim["status"] == "disputed" and claim["contradiction"]
    assert story["state"] == "disputed"
    # a draft cannot even be started on a disputed story
    r = editor.post(f"/stories/{story['id']}/drafts", {"category": "match_result", "platforms": ["x"]})
    assert r.status_code == 409 and r.json()["error"]["code"] == "STORY_NOT_VERIFIED"


def test_manual_link_submission(admin, editor):
    src = admin.post("/sources", {"name": "Links", "kind": "manual", "allowed_hosts": ["example.com"],
                                  "sport_id": football_id()}).json()
    r = editor.post("/source-items", {"source_id": src["id"], "url": "https://www.example.com/a?utm_source=x",
                                      "headline": "West Rovers appoint new head coach"})
    assert r.status_code == 201, r.text
    assert r.json()["item"]["canonical_url"] == "https://www.example.com/a"
    r = editor.post("/source-items", {"source_id": src["id"], "url": "https://evil.test/a", "headline": "x y z"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "LINK_NOT_ALLOWED"


def test_merge_and_split_preserve_history(admin, editor):
    rss = create_source(admin, name="Club news", kind="rss", endpoint="fixture://sample_feed.xml", tier=3,
                        rights_policy={"allow_model_input": True})
    sync(admin, rss["id"])
    lic = create_source(admin)
    sync(admin, lic["id"])
    preview = editor.get("/stories", params={"category": "preview"}).json()["items"][0]
    result = result_story(editor)
    r = editor.post(f"/stories/{preview['id']}/merge", {"target_story_id": result["id"], "reason": "test"})
    assert r.status_code == 200
    merged = editor.get(f"/stories/{preview['id']}").json()
    assert merged["state"] == "merged" and merged["merged_into_id"] == result["id"]
    target = editor.get(f"/stories/{result['id']}").json()
    preview_item = next(i for i in target["items"] if i["item_type"] == "fixture")
    r = editor.post(f"/stories/{result['id']}/split", {"item_ids": [preview_item["id"]]})
    assert r.status_code == 201
    assert any(e["action"] == "story.split" for e in admin.get("/audit-events").json()["items"])


@pytest.mark.parametrize("url,reason", [
    ("ftp://feeds.example.com/x", "only http"),
    ("http://evil.test/x", "allowlist"),
    ("http://user:pw@feeds.example.com/x", "credentials"),
])
def test_ssrf_policy_rejections(url, reason):
    with pytest.raises(netguard.FetchBlocked, match=reason):
        netguard.check_url(url, ["feeds.example.com"])


def test_private_addresses_blocked(monkeypatch):
    monkeypatch.setattr(netguard.socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("169.254.169.254", 80))])
    with pytest.raises(netguard.FetchBlocked, match="non-public"):
        netguard.check_url("http://feeds.example.com/x", ["feeds.example.com"])
    monkeypatch.setattr(netguard.socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("10.0.0.5", 80))])
    with pytest.raises(netguard.FetchBlocked):
        netguard.check_url("http://feeds.example.com/x", ["feeds.example.com"])


def test_canonical_url():
    assert canonical_url("HTTPS://Example.com/a/?utm_campaign=x&b=2&a=1#frag") == "https://example.com/a?a=1&b=2"


def test_long_feed_item_ids_are_shortened_stably():
    from app.ingest.normalize import EXTERNAL_ID_MAX, _fit_external_id

    long_id = "https://www.bbc.co.uk/sport/football/articles/abc?at_medium=RSS&at_campaign=rss" + "x" * 300
    out = _fit_external_id(long_id)
    assert len(out) <= EXTERNAL_ID_MAX and out == _fit_external_id(long_id)
    assert _fit_external_id("short-id") == "short-id" and _fit_external_id(None) is None
