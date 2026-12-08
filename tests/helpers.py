"""Shared flows used by several tests."""

from __future__ import annotations

from sqlalchemy import select

from app.db import SessionLocal
from app.models import Sport


def football_id() -> str:
    with SessionLocal() as db:
        return str(db.scalar(select(Sport.id).where(Sport.slug == "football")))


def create_source(admin, **over) -> dict:
    body = {"name": "Licensed results", "kind": "licensed_api", "endpoint": "fixture://licensed_results.json",
            "tier": 2, "sport_id": football_id(),
            "rights_policy": {"store_excerpt": True, "allow_model_input": True, "commercial_use": True,
                              "license": "demo", "attribution": "Data: Demo Sports Data"}}
    body.update(over)
    r = admin.post("/sources", body)
    assert r.status_code == 201, r.text
    return r.json()


def sync(admin, source_id: str) -> dict:
    r = admin.post(f"/sources/{source_id}/sync")
    assert r.status_code == 202, r.text
    job = admin.get(f"/jobs/{r.json()['job_id']}").json()
    assert job["state"] == "succeeded", job
    return job


def result_story(actor) -> dict:
    stories = actor.get("/stories", params={"category": "match_result"}).json()["items"]
    assert stories, "no match_result story"
    return actor.get(f"/stories/{stories[0]['id']}").json()


def connect(admin, platform: str) -> dict:
    r = admin.post(f"/social-accounts/connect/{platform}")
    assert r.status_code == 200, r.text
    url = r.json()["authorize_url"]
    path = url.split("://", 1)[1].split("/", 1)[1]
    cb = admin.client.get("/" + path)
    assert cb.status_code == 200, cb.text
    accts = [a for a in admin.get("/social-accounts").json() if a["platform"] == platform]
    assert accts and accts[0]["status"] == "active"
    return accts[0]


def approved_revision(admin, editor, reviewer, platforms=("x", "instagram", "facebook")) -> dict:
    """Ingest → verify → generate (+ render) → submit → approve. Returns the approved revision."""
    src = create_source(admin)
    sync(admin, src["id"])
    story = result_story(editor)
    assert story["state"] == "verified", story
    tmpl = next(t for t in editor.get("/templates").json() if t["slug"] == "full_time_v1")
    r = editor.post(f"/stories/{story['id']}/drafts", {"category": "match_result", "platforms": list(platforms),
                                                       "template_id": tmpl["id"]})
    assert r.status_code == 202, r.text
    job = editor.get(f"/jobs/{r.json()['job_id']}").json()
    assert job["state"] == "succeeded", job
    draft = editor.get(f"/drafts/{r.json()['draft_id']}").json()
    rev = draft["revisions"][-1]
    assert rev["validation"]["ok"], rev["validation"]
    r = editor.post(f"/revisions/{rev['id']}/submit")
    assert r.status_code == 200, r.text
    rev = r.json()
    r = reviewer.post(f"/revisions/{rev['id']}/decision", {"decision": "approve",
                                                           "expected_content_hash": rev["content_hash"]})
    assert r.status_code == 200, r.text
    return editor.get(f"/revisions/{rev['id']}").json()


def publish(publisher, revision_id: str, account_ids: list[str], key: str = "k-1", **extra):
    return publisher.post("/publish-jobs", {"revision_id": revision_id, "account_ids": account_ids, **extra},
                          headers={"Idempotency-Key": key})
