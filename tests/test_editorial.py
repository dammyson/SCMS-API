from app.db import SessionLocal
from app.models import Asset
from app.services.policy import source_similarity
from tests.helpers import approved_revision, create_source, result_story, sync


def _verified_story(admin, editor):
    src = create_source(admin)
    sync(admin, src["id"])
    return result_story(editor)


def test_generation_creates_evidenced_revision_with_rendered_graphic(admin, editor):
    story = _verified_story(admin, editor)
    tmpl = next(t for t in editor.get("/templates").json() if t["slug"] == "full_time_v1")
    r = editor.post(f"/stories/{story['id']}/drafts", {"category": "match_result",
                                                       "platforms": ["x", "instagram", "facebook"],
                                                       "template_id": tmpl["id"]})
    job = editor.get(f"/jobs/{r.json()['job_id']}").json()
    assert job["state"] == "succeeded", job
    assert job["result"]["render_job_id"]
    rev = editor.get(f"/drafts/{r.json()['draft_id']}").json()["revisions"][-1]
    assert rev["generated"] and rev["model"] == "mock-editorial-1" and rev["prompt_version"] == "editorial-v1"
    assert rev["validation"]["ok"], rev["validation"]
    claim = next(c for c in story["claims"] if c["fact_key"] == "result.score")
    assert rev["claim_refs"][0]["claim_id"] == claim["id"]
    x = next(v for v in rev["variants"] if v["platform"] == "x")
    assert x["caption"] == "FT: North City 2–1 East United."
    assert x["attribution"] == "Data: Demo Sports Data"
    ig = next(v for v in rev["variants"] if v["platform"] == "instagram")
    assert len(ig["media_asset_ids"]) == 1
    with SessionLocal() as db:
        asset = db.get(Asset, __import__("uuid").UUID(ig["media_asset_ids"][0]))
        assert (asset.width, asset.height) == (1080, 1350)  # 4:5 for Instagram
        assert asset.provenance["template_version"] == 1 and asset.hash


def test_unsupported_number_and_fake_quote_block_submission(admin, editor):
    story = _verified_story(admin, editor)
    r = editor.post(f"/stories/{story['id']}/drafts", {"category": "match_result", "platforms": ["x"]})
    draft = editor.get(f"/drafts/{r.json()['draft_id']}").json()
    claim = next(c for c in story["claims"] if c["fact_key"] == "result.score")
    body = {"expected_version": draft["version"], "headline": "North City edge East United",
            "claim_refs": [{"claim_id": claim["id"], "evidence_ids": [claim["evidence"][0]["id"]]}],
            "variants": [{"platform": "x", "caption": 'FT: North City 3–1 East United. "We deserved it"'}]}
    r = editor.post(f"/drafts/{draft['id']}/revisions", body)
    assert r.status_code == 201
    codes = {i["code"] for i in r.json()["validation"]["issues"]}
    assert {"NUMBER_UNSUPPORTED", "QUOTE_UNSUPPORTED"} <= codes
    r = editor.post(f"/revisions/{r.json()['id']}/submit")
    assert r.status_code == 422 and r.json()["error"]["code"] == "REVISION_INVALID"


def test_stale_draft_version_conflicts(admin, editor):
    story = _verified_story(admin, editor)
    r = editor.post(f"/stories/{story['id']}/drafts", {"category": "match_result", "platforms": ["x"]})
    draft = editor.get(f"/drafts/{r.json()['draft_id']}").json()
    claim = story["claims"][0]
    body = {"expected_version": draft["version"] - 1, "headline": "Another headline here",
            "claim_refs": [{"claim_id": claim["id"], "evidence_ids": [claim["evidence"][0]["id"]]}],
            "variants": [{"platform": "x", "caption": "FT: North City 2–1 East United."}]}
    r = editor.post(f"/drafts/{draft['id']}/revisions", body)
    assert r.status_code == 409 and r.json()["error"]["code"] == "VERSION_CONFLICT"


def test_self_approval_blocked_and_reason_required(admin, editor, reviewer, client):
    story = _verified_story(admin, editor)
    r = editor.post(f"/stories/{story['id']}/drafts", {"category": "match_result", "platforms": ["x"]})
    draft = editor.get(f"/drafts/{r.json()['draft_id']}").json()
    claim = story["claims"][0]
    body = {"expected_version": draft["version"], "headline": "North City edge East United",
            "claim_refs": [{"claim_id": claim["id"], "evidence_ids": [claim["evidence"][0]["id"]]}],
            "variants": [{"platform": "x", "caption": "Full time in the Demo League: North City 2–1 East United."}]}
    rev = editor.post(f"/drafts/{draft['id']}/revisions", body).json()
    assert editor.post(f"/revisions/{rev['id']}/submit").status_code == 200
    # an admin who authored it cannot approve it either: grant editor the approve permission
    from tests.conftest import Actor, make_user

    both = Actor(client, make_user("both@example.com", "editor", "reviewer"))
    rev2 = both.post(f"/drafts/{draft['id']}/revisions", {**body, "expected_version": draft["version"] + 1,
                                                          "headline": "North City see off East United"}).json()
    assert both.post(f"/revisions/{rev2['id']}/submit").status_code == 200
    r = both.post(f"/revisions/{rev2['id']}/decision", {"decision": "approve"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "SELF_APPROVAL"
    r = reviewer.post(f"/revisions/{rev2['id']}/decision", {"decision": "reject"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "REASON_REQUIRED"
    r = reviewer.post(f"/revisions/{rev2['id']}/decision", {"decision": "approve", "expected_content_hash": "x"})
    assert r.status_code == 409


def test_approval_queue_and_hash_binding(admin, editor, reviewer):
    rev = approved_revision(admin, editor, reviewer)
    assert rev["state"] == "approved" and rev["content_hash"]
    queue = reviewer.get("/approvals", params={"state": "approved"}).json()["items"]
    assert queue[0]["approvals"][0]["approved_content_hash"] == rev["content_hash"]


def test_rumour_must_be_decided_and_labelled(admin, editor, reviewer):
    rss = create_source(admin, name="Club news", kind="rss", endpoint="fixture://sample_feed.xml", tier=3,
                        rights_policy={"allow_model_input": True})
    sync(admin, rss["id"])
    story = next(s for s in editor.get("/stories").json()["items"] if "linked" in s["title"])
    editor.post(f"/stories/{story['id']}/verify")
    story = editor.get(f"/stories/{story['id']}").json()
    claim = story["claims"][0]
    r = editor.post(f"/stories/{story['id']}/drafts", {"category": "transfer", "platforms": ["x"]})
    assert r.status_code == 409  # not verified while the rumour is undecided
    r = editor.patch(f"/claims/{claim['id']}", {"expected_version": claim["version"], "status": "rumor",
                                                 "label": "rumor", "reason": "Run as clearly labelled rumour"})
    assert r.status_code == 200, r.text
    story = editor.get(f"/stories/{story['id']}").json()
    assert story["state"] == "verified" or story["state"] == "researching"


def test_similarity_metric():
    src = ["North City snatch a dramatic late winner against East United at home"]
    assert source_similarity("North City snatch a dramatic late winner against East United", src) > 0.9
    assert source_similarity("FT: North City 2–1 East United.", src) < 0.3
