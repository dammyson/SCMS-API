"""Roundup stories: several games' verified facts in one post, originals untouched (no network)."""

from __future__ import annotations

from tests.helpers import create_source, sync


def _game_stories(actor) -> list[dict]:
    out = []
    for s in actor.get("/stories").json()["items"]:
        d = actor.get(f"/stories/{s['id']}").json()
        if any(c["claim_type"] in ("score", "fixture") and c["status"] == "verified" for c in d["claims"]):
            out.append(d)
    return out


def test_roundup_copies_verified_facts_and_drafts_cleanly(admin, editor):
    sync(admin, create_source(admin)["id"])
    games = _game_stories(editor)
    assert len(games) >= 2, [g["title"] for g in games]
    ids = [g["id"] for g in games[:2]]

    r = editor.post("/stories/roundup", {"story_ids": ids})
    assert r.status_code == 201, r.text
    roundup = r.json()
    assert roundup["state"] == "verified" and roundup["category"] == "result"
    assert len(roundup["claims"]) == 2
    assert all(c["status"] == "verified" and c["evidence"] for c in roundup["claims"])
    assert {c["fact_key"].split(".", 1)[0] for c in roundup["claims"]} == {"game1", "game2"}

    # The original games keep their own facts and can still be posted on their own.
    for g in games[:2]:
        again = editor.get(f"/stories/{g['id']}").json()
        assert again["state"] == g["state"] and len(again["claims"]) == len(g["claims"])

    # A draft written from the roundup passes the fact checks (every number backed by a copied claim).
    r = editor.post(f"/stories/{roundup['id']}/drafts", {"category": "match_result", "platforms": ["x"]})
    assert r.status_code == 202, r.text
    assert editor.get(f"/jobs/{r.json()['job_id']}").json()["state"] == "succeeded"
    rev = editor.get(f"/drafts/{r.json()['draft_id']}").json()["revisions"][-1]
    assert rev["validation"]["ok"], rev["validation"]

    events = admin.get("/audit-events", params={"action": "story.roundup_created"}).json()["items"]
    assert events and events[0]["entity_id"] == roundup["id"]


def test_roundup_needs_two_games_with_facts(admin, editor):
    sync(admin, create_source(admin)["id"])
    games = _game_stories(editor)
    r = editor.post("/stories/roundup", {"story_ids": [games[0]["id"]]})
    assert r.status_code == 422  # at least two stories
    others = [s["id"] for s in editor.get("/stories").json()["items"] if s["id"] not in {g["id"] for g in games}]
    if others:
        r = editor.post("/stories/roundup", {"story_ids": [games[0]["id"], others[0]]})
        assert r.status_code == 422 and "at least two games" in r.text


def test_roundup_requires_story_write(admin, client):
    assert client.post("/api/v1/stories/roundup", json={"story_ids": []}).status_code == 401
