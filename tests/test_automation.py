"""Automation: verified stories become drafts, then review-queue items or scheduled posts, per rule.

Everything here runs against the mock providers (PUBLISH_MODE=dry_run, no live platforms)."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.config import settings
from app.db import SessionLocal
from app.domain.states import StoryState
from app.models import Approval, AuditEvent, Draft, PublishJob, Story, User
from app.models.base import utcnow
from app.providers.mock import MockProvider
from app.services.automation import SYSTEM_EMAIL
from app.workers.registry import execute, relay
from tests.helpers import connect, create_source, football_id, sync


@pytest.fixture
def server_allows(monkeypatch):
    monkeypatch.setattr(settings, "automation_auto_publish_enabled", True)


def make_rule(admin, mode: str, platforms=("x", "instagram", "facebook"), **quotas) -> dict:
    r = admin.post("/automation-rules", {"name": f"results {mode}", "category": "match_result",
                                         "sport_id": football_id(), "mode": mode, "enabled": True,
                                         "platforms": list(platforms), "quotas": quotas})
    assert r.status_code == 201, r.text
    return r.json()


def switch(admin, enabled: bool):
    return admin.post("/automation/autopost", {"enabled": enabled, "reason": "test"})


def ingest(admin):
    sync(admin, create_source(admin)["id"])


def automated_drafts() -> list[Draft]:
    with SessionLocal() as db:
        return list(db.scalars(select(Draft).where(Draft.automation_rule_id.is_not(None))))


def jobs() -> list[PublishJob]:
    with SessionLocal() as db:
        return list(db.scalars(select(PublishJob)))


def actions() -> set[str]:
    with SessionLocal() as db:
        return set(db.scalars(select(AuditEvent.action)))


def test_auto_draft_lands_in_review_queue(admin):
    for p in ("x", "instagram", "facebook"):
        connect(admin, p)
    make_rule(admin, "auto_draft")
    ingest(admin)
    drafts = automated_drafts()
    assert drafts, "rule did not draft the verified result"
    rev = drafts[0].revisions[-1]
    assert rev.state == "in_review" and rev.author_id is None
    assert all(v.media_asset_ids for v in rev.variants), "card render should be attached before submit"
    assert jobs() == []


def test_auto_publish_with_switch_off_goes_to_review(admin, server_allows):
    for p in ("x", "instagram", "facebook"):
        connect(admin, p)
    make_rule(admin, "auto_publish", hold_minutes=0)
    ingest(admin)
    assert automated_drafts()[0].revisions[-1].state == "in_review"
    assert jobs() == []
    assert "automation.queued_for_review" in actions()


def test_auto_publish_now_posts_everywhere(admin, server_allows):
    accts = {p: connect(admin, p) for p in ("x", "instagram", "facebook")}
    assert switch(admin, True).status_code == 200
    make_rule(admin, "auto_publish", hold_minutes=0)
    ingest(admin)
    rev = automated_drafts()[0].revisions[-1]
    assert rev.state == "approved"
    js = jobs()
    assert {j.platform for j in js} == set(accts)
    assert all(j.state == "published" for j in js), [(j.platform, j.state, j.safe_error) for j in js]
    assert sum(len(v) for v in MockProvider.posts.values()) == 3
    with SessionLocal() as db:
        bot = db.scalar(select(User).where(User.email == SYSTEM_EMAIL))
        assert bot.status == "disabled" and bot.password_hash is None
        approval = db.scalar(select(Approval).where(Approval.revision_id == rev.id))
        assert approval.approver_id == bot.id
    assert {"automation.scheduled", "revision.approve", "publish_job.published"} <= actions()


def test_hold_window_schedules_and_switch_off_cancels(admin, server_allows):
    for p in ("x", "facebook"):
        connect(admin, p)
    switch(admin, True)
    make_rule(admin, "auto_publish", platforms=("x", "facebook"), hold_minutes=30)
    ingest(admin)
    js = jobs()
    assert {j.platform for j in js} == {"x", "facebook"}
    soon = utcnow() + timedelta(minutes=25)
    for j in js:
        at = j.scheduled_at if j.scheduled_at.tzinfo else j.scheduled_at.replace(tzinfo=soon.tzinfo)
        assert j.state == "scheduled" and at > soon
    assert MockProvider.posts == {} or sum(len(v) for v in MockProvider.posts.values()) == 0
    assert admin.get("/automation/autopost").json()["pending_jobs"] == 2

    r = switch(admin, False)
    assert r.status_code == 200 and r.json()["cancelled_jobs"] == 2
    assert all(j.state == "cancelled" for j in jobs())


def test_reopened_story_stops_held_post(admin, server_allows):
    connect(admin, "x")
    switch(admin, True)
    make_rule(admin, "auto_publish", platforms=("x",), hold_minutes=30)
    ingest(admin)
    with SessionLocal() as db:
        job = db.scalar(select(PublishJob))
        story = db.get(Story, db.get(Draft, automated_drafts()[0].id).story_id)
        story.state = StoryState.researching  # new evidence arrived during the hold
        job.next_attempt_at = utcnow() - timedelta(seconds=1)
        db.commit()
    execute("publish.dispatch", {})
    relay()
    job = jobs()[0]
    assert job.state == "failed" and job.error_code == "AUTOMATION_STORY_CHANGED"
    assert sum(len(v) for v in MockProvider.posts.values()) == 0


def test_min_gap_spaces_automated_posts(admin, server_allows):
    from app.models import SocialAccount
    from app.services.automation import _slot, system_user

    connect(admin, "x")
    switch(admin, True)
    make_rule(admin, "auto_publish", platforms=("x",), hold_minutes=30, min_gap_minutes=90)
    ingest(admin)
    (first,) = jobs()
    with SessionLocal() as db:
        acct = db.get(SocialAccount, first.account_id)
        bot = system_user(db)
        last = first.scheduled_at if first.scheduled_at.tzinfo else first.scheduled_at.replace(tzinfo=utcnow().tzinfo)
        # the next automated post on this account waits 90 minutes after the previous one...
        assert _slot(db, acct, utcnow(), 90, bot.id) == last + timedelta(minutes=90)
        # ...unless its own hold already ends later
        later = last + timedelta(hours=5)
        assert _slot(db, acct, later, 90, bot.id) == later
        assert _slot(db, acct, utcnow(), 0, bot.id) <= utcnow()


def test_switch_requires_server_permission(admin):
    r = switch(admin, True)
    assert r.status_code == 409 and r.json()["error"]["code"] == "AUTO_PUBLISH_DISABLED"
    state = admin.get("/automation/autopost").json()
    assert state["enabled"] is False and state["server_allows"] is False


def test_switch_needs_automation_permission(editor):
    assert editor.post("/automation/autopost", {"enabled": True}).status_code == 403


# --- the app's own card designs (headless browser stubbed: tests never launch Chromium) --------

def _png(size) -> bytes:
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", size, (10, 20, 60)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def studio_cards(monkeypatch):
    from app.render import studio

    calls = []

    def fake_draw(story, headline, brand, ratios):
        calls.append({"story": story, "headline": headline, "brand": brand, "ratios": ratios})
        return "sf_result", {"home": "A", "away": "B"}, {r: _png(studio.POST_SIZES[r]) for r in ratios}

    monkeypatch.setattr(studio, "available", lambda: True)
    monkeypatch.setattr(studio, "draw_cards", fake_draw)
    return calls


def test_automated_posts_use_the_apps_card_designs(admin, server_allows, studio_cards):
    for p in ("x", "instagram", "facebook"):
        connect(admin, p)
    switch(admin, True)
    make_rule(admin, "auto_publish", hold_minutes=0)
    ingest(admin)
    assert len(studio_cards) == 1
    call = studio_cards[0]
    assert call["ratios"] == ["16:9", "1:1", "4:5"]
    assert any(c["claim_type"] == "score" for c in call["story"]["claims"])
    with SessionLocal() as db:
        from app.models import Asset, Template

        d = db.scalar(select(Draft).where(Draft.automation_rule_id.is_not(None)))
        assert db.get(Template, d.template_id).slug == "sf_result_v1"
        rev = d.revisions[-1]
        assert rev.state == "approved"
        sizes = {v.platform: (lambda a: (a.width, a.height))(db.get(Asset, uuid.UUID(v.media_asset_ids[0])))
                 for v in rev.variants}
        assert sizes == {"x": (1600, 900), "instagram": (1080, 1350), "facebook": (1080, 1080)}
        assert db.get(Asset, uuid.UUID(rev.variants[0].media_asset_ids[0])).provenance["renderer"] == "studio-auto"
    assert all(j.state == "published" for j in jobs())


def test_card_that_cant_be_drawn_holds_the_draft(admin, server_allows, monkeypatch):
    from app.render import studio

    def broken(*a, **k):
        raise studio.CardError("The sf_matchday card needs Kickoff.")

    monkeypatch.setattr(studio, "available", lambda: True)
    monkeypatch.setattr(studio, "draw_cards", broken)
    for p in ("x", "instagram", "facebook"):
        connect(admin, p)
    switch(admin, True)
    make_rule(admin, "auto_publish", hold_minutes=0)
    ingest(admin)
    rev = automated_drafts()[0].revisions[-1]
    assert rev.state == "draft"  # left for a person, never posted with a plain card
    assert all(not v.media_asset_ids for v in rev.variants)
    assert jobs() == []
    with SessionLocal() as db:
        held = db.scalar(select(AuditEvent).where(AuditEvent.action == "automation.held"))
        assert "Kickoff" in held.summary["reason"]
