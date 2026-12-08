"""Milestone 3: full story → approved revision → publish/log, plus idempotency."""

from app.providers.mock import MockProvider
from tests.helpers import approved_revision, connect, publish


def test_end_to_end_publish_to_all_platforms(admin, editor, reviewer, publisher):
    rev = approved_revision(admin, editor, reviewer)
    accts = [connect(admin, p) for p in ("x", "instagram", "facebook")]
    r = publish(publisher, rev["id"], [a["id"] for a in accts])
    assert r.status_code == 202, r.text
    jobs = r.json()["jobs"]
    assert {j["platform"] for j in jobs} == {"x", "instagram", "facebook"}
    for j in jobs:
        d = publisher.get(f"/publish-jobs/{j['id']}").json()
        assert d["state"] == "published", d
        assert d["remote_post_id"] and d["remote_url"]
        assert d["attempts"][0]["outcome"] == "success" and d["attempts"][0]["ended_at"]
    ig = next(j for j in jobs if j["platform"] == "instagram")
    assert publisher.get(f"/publish-jobs/{ig['id']}").json()["attempts"][0]["remote_container_id"]
    posts = MockProvider.posts
    assert sum(len(v) for v in posts.values()) == 3
    assert next(iter(posts["mock-instagram-1"]))["media"] == 1
    actions = {e["action"] for e in admin.get("/audit-events").json()["items"]}
    assert {"publish_job.created", "publish_job.published", "revision.approve"} <= actions


def test_publish_requires_approval_of_exact_revision(admin, editor, reviewer, publisher):
    rev = approved_revision(admin, editor, reviewer)
    acct = connect(admin, "x")
    draft = editor.get(f"/drafts/{rev['draft_id']}").json()
    # new unapproved revision on the same draft
    body = {"expected_version": draft["version"], "headline": rev["headline"], "claim_refs": rev["claim_refs"],
            "variants": [{"platform": v["platform"], "caption": v["caption"], "media_asset_ids": v["media_asset_ids"],
                          "alt_text": v["alt_text"]} for v in rev["variants"]]}
    new_rev = editor.post(f"/drafts/{draft['id']}/revisions", body).json()
    r = publish(publisher, new_rev["id"], [acct["id"]])
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "REVISION_NOT_APPROVED"
    assert r.json()["error"]["message"] == "Approve this exact revision before publishing."


def test_idempotency_key_semantics(admin, editor, reviewer, publisher):
    rev = approved_revision(admin, editor, reviewer)
    acct = connect(admin, "x")
    first = publish(publisher, rev["id"], [acct["id"]], key="schedule-018")
    again = publish(publisher, rev["id"], [acct["id"]], key="schedule-018")
    assert first.status_code == again.status_code == 202
    assert first.json()["jobs"][0]["id"] == again.json()["jobs"][0]["id"]
    changed = publish(publisher, rev["id"], [acct["id"]], key="schedule-018",
                      scheduled_at="2030-01-01T00:00:00Z")
    assert changed.status_code == 409 and changed.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    dup = publish(publisher, rev["id"], [acct["id"]], key="another-key")
    assert dup.status_code == 409 and dup.json()["error"]["code"] == "ALREADY_SCHEDULED"
    missing = publisher.post("/publish-jobs", {"revision_id": rev["id"], "account_ids": [acct["id"]]})
    assert missing.status_code == 422
    assert sum(len(v) for v in MockProvider.posts.values()) == 1


def test_schedule_reschedule_cancel(admin, editor, reviewer, publisher):
    rev = approved_revision(admin, editor, reviewer)
    acct = connect(admin, "facebook")
    r = publish(publisher, rev["id"], [acct["id"]], scheduled_at="2030-01-01T10:00:00Z")
    job = publisher.get(f"/publish-jobs/{r.json()['jobs'][0]['id']}").json()
    assert job["state"] == "scheduled"
    r = publisher.patch(f"/publish-jobs/{job['id']}", {"expected_version": job["version"] - 1,
                                                       "scheduled_at": "2030-01-02T10:00:00Z"})
    assert r.status_code == 409
    r = publisher.patch(f"/publish-jobs/{job['id']}", {"expected_version": job["version"],
                                                       "scheduled_at": "2030-01-02T10:00:00Z"})
    assert r.status_code == 200 and r.json()["scheduled_at"].startswith("2030-01-02")
    r = publisher.post(f"/publish-jobs/{job['id']}/cancel", {"reason": "story pulled"})
    assert r.status_code == 200 and r.json()["state"] == "cancelled"
    r = publisher.post(f"/publish-jobs/{job['id']}/cancel", {})
    assert r.status_code == 409
    listed = publisher.get("/publish-jobs", params={"status": "cancelled"}).json()["items"]
    assert [j["id"] for j in listed] == [job["id"]]


def test_correction_requires_fresh_approval(admin, editor, reviewer, publisher):
    rev = approved_revision(admin, editor, reviewer, platforms=("x",))
    acct = connect(admin, "x")
    job = publish(publisher, rev["id"], [acct["id"]]).json()["jobs"][0]
    draft = editor.get(f"/drafts/{rev['draft_id']}").json()
    body = {"expected_version": draft["version"], "headline": "Correction: North City edge East United",
            "claim_refs": rev["claim_refs"],
            "variants": [{"platform": "x", "caption": "Correction: FT North City 2–1 East United (Demo League)."}]}
    corrected = editor.post(f"/drafts/{draft['id']}/revisions", body).json()
    story_id = draft["story_id"]
    r = editor.post(f"/stories/{story_id}/corrections", {"prior_job_ids": [job["id"]],
                                                         "corrected_revision_id": corrected["id"],
                                                         "reason": "Competition name missing", "action": "reply"})
    assert r.status_code == 201, r.text
    corr = r.json()
    assert editor.get(f"/revisions/{corrected['id']}").json()["state"] == "in_review"
    r = publish(publisher, corrected["id"], [acct["id"]], key="corr-1", correction_id=corr["id"])
    assert r.status_code == 409 and r.json()["error"]["code"] == "REVISION_NOT_APPROVED"
    reviewer.post(f"/revisions/{corrected['id']}/decision", {"decision": "approve"})
    r = publish(publisher, corrected["id"], [acct["id"]], key="corr-2", correction_id=corr["id"])
    assert r.status_code == 202, r.text
    cjob = publisher.get(f"/publish-jobs/{r.json()['jobs'][0]['id']}").json()
    assert cjob["state"] == "published" and cjob["kind"] == "correction"
    posts = MockProvider.posts["mock-x-1"]
    assert posts[-1]["reply_to"] == publisher.get(f"/publish-jobs/{job['id']}").json()["remote_post_id"]
    # the original published job is untouched (no deleting to fake atomicity)
    assert publisher.get(f"/publish-jobs/{job['id']}").json()["state"] == "published"


def test_dashboard_analytics_and_health(admin, editor, reviewer, publisher):
    rev = approved_revision(admin, editor, reviewer, platforms=("x",))
    acct = connect(admin, "x")
    publish(publisher, rev["id"], [acct["id"]])
    from app.db import SessionLocal
    from app.services.analytics import collect_metrics

    with SessionLocal() as db:
        assert collect_metrics(db) > 0
        db.commit()
    a = admin.get("/analytics").json()
    assert a["posts"] and a["posts"][0]["metrics"] and a["freshness"]["latest_measured_at"]
    d = admin.get("/dashboard").json()
    assert d["deliveries_by_state"]["published"] == 1 and d["unknown_deliveries"] == 0
    h = admin.get("/health/integrations").json()
    assert h["publish_mode"] == "dry_run" and h["accounts"][0]["healthy"]
