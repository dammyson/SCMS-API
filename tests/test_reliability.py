"""Milestone 4: 429, bad token, partial success, duplicate submission, timeout after provider
accepts, concurrent edits, pause and expired rights. No duplicate post on an ambiguous outcome."""

import uuid
from datetime import timedelta

from app.db import SessionLocal
from app.models import Asset, PublishJob
from app.models.base import utcnow
from app.providers.mock import MockProvider
from app.services.publishing import dispatch_due, expire_leases
from app.workers.registry import relay
from tests.helpers import approved_revision, connect, publish


def _job(publisher, job_id):
    return publisher.get(f"/publish-jobs/{job_id}").json()


def _make_due(job_id):
    with SessionLocal() as db:
        j = db.get(PublishJob, uuid.UUID(job_id))
        j.next_attempt_at = utcnow() - timedelta(seconds=1)
        db.commit()
        dispatch_due(db)
        db.commit()
    relay()


def test_rate_limit_then_retry_succeeds(admin, editor, reviewer, publisher):
    rev = approved_revision(admin, editor, reviewer, platforms=("x",))
    acct = connect(admin, "x")
    MockProvider.script["x"] = ["transient"]
    job = publish(publisher, rev["id"], [acct["id"]]).json()["jobs"][0]
    d = _job(publisher, job["id"])
    assert d["state"] == "retry_wait" and d["error_code"] == "RATE_LIMITED"
    assert d["attempts"][0]["outcome"] == "transient_error" and d["attempts"][0]["http_status"] == 429
    _make_due(job["id"])
    d = _job(publisher, job["id"])
    assert d["state"] == "published" and d["attempt_count"] == 2
    assert len(MockProvider.posts["mock-x-1"]) == 1


def test_bad_token_stops_account(admin, editor, reviewer, publisher):
    rev = approved_revision(admin, editor, reviewer, platforms=("x",))
    acct = connect(admin, "x")
    MockProvider.script["x"] = ["auth", "auth"]
    job = publish(publisher, rev["id"], [acct["id"]]).json()["jobs"][0]
    # first 401: the token is refreshed once and the send retried
    d = _job(publisher, job["id"])
    assert d["state"] == "retry_wait" and d["error_code"] == "TOKEN_REFRESHED"
    _make_due(job["id"])
    # the refreshed token is refused too: the grant is gone, so stop the account
    assert _job(publisher, job["id"])["state"] == "failed"
    acct_now = next(a for a in admin.get("/social-accounts").json() if a["id"] == acct["id"])
    assert acct_now["status"] == "auth_error"
    r = publisher.post(f"/publish-jobs/{job['id']}/retry")
    assert r.status_code == 409 and r.json()["error"]["code"] == "ACCOUNT_NOT_ACTIVE"


def test_expired_token_refreshed_after_401_then_published(admin, editor, reviewer, publisher):
    rev = approved_revision(admin, editor, reviewer, platforms=("x",))
    acct = connect(admin, "x")
    MockProvider.script["x"] = ["auth"]
    job = publish(publisher, rev["id"], [acct["id"]]).json()["jobs"][0]
    _make_due(job["id"])
    assert _job(publisher, job["id"])["state"] == "published"
    acct_now = next(a for a in admin.get("/social-accounts").json() if a["id"] == acct["id"])
    assert acct_now["status"] == "active"


def test_partial_success_retries_only_failed_target(admin, editor, reviewer, publisher):
    rev = approved_revision(admin, editor, reviewer, platforms=("x", "facebook"))
    x, fb = connect(admin, "x"), connect(admin, "facebook")
    MockProvider.script["facebook"] = ["permanent"]
    jobs = {j["platform"]: j for j in publish(publisher, rev["id"], [x["id"], fb["id"]]).json()["jobs"]}
    assert _job(publisher, jobs["x"]["id"])["state"] == "published"
    assert _job(publisher, jobs["facebook"]["id"])["state"] == "failed"
    r = publisher.post(f"/publish-jobs/{jobs['facebook']['id']}/retry")
    assert r.status_code == 200
    assert _job(publisher, jobs["facebook"]["id"])["state"] == "published"
    assert len(MockProvider.posts["mock-x-1"]) == 1 and len(MockProvider.posts["mock-facebook-1"]) == 1
    r = publisher.post(f"/publish-jobs/{jobs['x']['id']}/retry")
    assert r.status_code == 409


def test_timeout_after_provider_accepts_is_reconciled_not_reposted(admin, editor, reviewer, publisher):
    rev = approved_revision(admin, editor, reviewer, platforms=("x",))
    acct = connect(admin, "x")
    MockProvider.script["x"] = ["unknown_after_send"]
    job = publish(publisher, rev["id"], [acct["id"]]).json()["jobs"][0]
    d = _job(publisher, job["id"])
    assert d["state"] == "unknown" and d["attempts"][0]["outcome"] == "unknown"
    r = publisher.post(f"/publish-jobs/{job['id']}/retry")
    assert r.status_code == 409 and r.json()["error"]["code"] == "RECONCILE_REQUIRED"
    health = admin.get("/health/integrations").json()
    assert any(a["code"] == "UNKNOWN_DELIVERIES" for a in health["alerts"])
    r = publisher.post(f"/publish-jobs/{job['id']}/reconcile", {})
    assert r.status_code == 200 and r.json()["resolved"] and r.json()["state"] == "published"
    posts = MockProvider.posts["mock-x-1"]
    assert len(posts) == 1 and r.json()["remote_post_id"] == posts[0]["id"]


def test_timeout_without_post_reconciles_to_failed_then_retry(admin, editor, reviewer, publisher):
    rev = approved_revision(admin, editor, reviewer, platforms=("x",))
    acct = connect(admin, "x")
    MockProvider.script["x"] = ["unknown_not_sent"]
    job = publish(publisher, rev["id"], [acct["id"]]).json()["jobs"][0]
    r = publisher.post(f"/publish-jobs/{job['id']}/reconcile", {})
    assert r.json()["state"] == "failed"
    assert publisher.post(f"/publish-jobs/{job['id']}/retry").status_code == 200
    assert _job(publisher, job["id"])["state"] == "published"
    assert len(MockProvider.posts["mock-x-1"]) == 1


def test_operator_records_outcome(admin, editor, reviewer, publisher):
    rev = approved_revision(admin, editor, reviewer, platforms=("x",))
    acct = connect(admin, "x")
    MockProvider.script["x"] = ["unknown_not_sent"]
    job = publish(publisher, rev["id"], [acct["id"]]).json()["jobs"][0]
    r = publisher.post(f"/publish-jobs/{job['id']}/reconcile", {"outcome": "published"})
    assert r.status_code == 422
    r = publisher.post(f"/publish-jobs/{job['id']}/reconcile",
                       {"outcome": "published", "remote_post_id": "123", "note": "seen on profile"})
    assert r.json()["state"] == "published"
    assert editor.post(f"/publish-jobs/{job['id']}/reconcile", {}).status_code == 403


def test_worker_crash_mid_send_becomes_unknown(admin, editor, reviewer, publisher):
    rev = approved_revision(admin, editor, reviewer, platforms=("x",))
    acct = connect(admin, "x")
    job = publish(publisher, rev["id"], [acct["id"]], scheduled_at="2030-01-01T00:00:00Z").json()["jobs"][0]
    with SessionLocal() as db:
        j = db.get(PublishJob, uuid.UUID(job["id"]))
        j.state, j.lease_until = "publishing", utcnow() - timedelta(seconds=1)
        db.commit()
        assert expire_leases(db) == 1
        db.commit()
    assert _job(publisher, job["id"])["state"] == "unknown"
    assert MockProvider.posts == {}


def test_emergency_pause_and_resume(admin, editor, reviewer, publisher):
    rev = approved_revision(admin, editor, reviewer, platforms=("x",))
    acct = connect(admin, "x")
    assert publisher.post("/publishing/pause", {"reason": "incident"}).status_code == 200
    job = publish(publisher, rev["id"], [acct["id"]]).json()["jobs"][0]
    assert _job(publisher, job["id"])["state"] == "scheduled"
    assert MockProvider.posts == {}
    assert publisher.post("/publishing/resume", {"reason": "resolved"}).status_code == 200
    assert _job(publisher, job["id"])["state"] == "published"
    actions = [e["action"] for e in admin.get("/audit-events").json()["items"]]
    assert "publishing.paused" in actions and "publishing.resumed" in actions


def test_expired_asset_rights_block_at_send_time(admin, editor, reviewer, publisher):
    rev = approved_revision(admin, editor, reviewer, platforms=("instagram",))
    acct = connect(admin, "instagram")
    job = publish(publisher, rev["id"], [acct["id"]], scheduled_at="2030-01-01T00:00:00Z").json()["jobs"][0]
    asset_id = rev["variants"][0]["media_asset_ids"][0]
    with SessionLocal() as db:
        db.get(Asset, uuid.UUID(asset_id)).expires_at = utcnow() - timedelta(minutes=1)
        db.commit()
    _make_due(job["id"])
    d = _job(publisher, job["id"])
    assert d["state"] == "failed" and d["error_code"] == "POLICY_BLOCKED" and "ASSET_EXPIRED" in d["safe_error"]
    assert d["attempts"] == [] and MockProvider.posts == {}


def test_disputed_claim_after_approval_blocks_send(admin, editor, reviewer, publisher):
    rev = approved_revision(admin, editor, reviewer, platforms=("x",))
    acct = connect(admin, "x")
    job = publish(publisher, rev["id"], [acct["id"]], scheduled_at="2030-01-01T00:00:00Z").json()["jobs"][0]
    claim_id = rev["claim_refs"][0]["claim_id"]
    with SessionLocal() as db:
        from app.models import Claim

        c = db.get(Claim, uuid.UUID(claim_id))
        c.status, c.contradiction = "disputed", True
        db.commit()
    _make_due(job["id"])
    d = _job(publisher, job["id"])
    assert d["state"] == "failed" and "CLAIM_DISPUTED" in d["safe_error"]


def test_new_approval_supersedes_and_cancels_unsent(admin, editor, reviewer, publisher):
    rev = approved_revision(admin, editor, reviewer, platforms=("x",))
    acct = connect(admin, "x")
    job = publish(publisher, rev["id"], [acct["id"]], scheduled_at="2030-01-01T00:00:00Z").json()["jobs"][0]
    draft = editor.get(f"/drafts/{rev['draft_id']}").json()
    body = {"expected_version": draft["version"], "headline": "North City hold on against East United",
            "claim_refs": rev["claim_refs"],
            "variants": [{"platform": "x", "caption": "Full time: North City 2–1 East United."}]}
    new = editor.post(f"/drafts/{draft['id']}/revisions", body).json()
    editor.post(f"/revisions/{new['id']}/submit")
    assert reviewer.post(f"/revisions/{new['id']}/decision", {"decision": "approve"}).status_code == 200
    assert editor.get(f"/revisions/{rev['id']}").json()["state"] == "superseded"
    d = _job(publisher, job["id"])
    assert d["state"] == "cancelled" and d["error_code"] == "SUPERSEDED"


def test_disconnect_cancels_unsent_and_revokes(admin, editor, reviewer, publisher):
    rev = approved_revision(admin, editor, reviewer, platforms=("x",))
    acct = connect(admin, "x")
    job = publish(publisher, rev["id"], [acct["id"]], scheduled_at="2030-01-01T00:00:00Z").json()["jobs"][0]
    r = admin.post(f"/social-accounts/{acct['id']}/disconnect")
    assert r.status_code == 200 and r.json()["revoked"] and r.json()["cancelled_jobs"] == 1
    assert _job(publisher, job["id"])["state"] == "cancelled"


def test_account_pause_defers_delivery(admin, editor, reviewer, publisher):
    rev = approved_revision(admin, editor, reviewer, platforms=("x",))
    acct = connect(admin, "x")
    job = publish(publisher, rev["id"], [acct["id"]], scheduled_at="2030-01-01T00:00:00Z").json()["jobs"][0]
    admin.post(f"/social-accounts/{acct['id']}/pause", {"reason": "brand review"})
    _make_due(job["id"])
    assert _job(publisher, job["id"])["state"] == "scheduled"
    admin.post(f"/social-accounts/{acct['id']}/resume", {})
    _make_due(job["id"])
    assert _job(publisher, job["id"])["state"] == "published"


def test_oauth_state_is_single_use_and_signed(admin, client):
    r = admin.post("/social-accounts/connect/x")
    path = "/" + r.json()["authorize_url"].split("://", 1)[1].split("/", 1)[1]
    assert client.get(path).status_code == 200
    assert client.get(path).status_code == 400  # replay
    bad = path.split("state=")[0] + "state=forged"
    assert client.get(bad).status_code == 400
