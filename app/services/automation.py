"""Automation rules. MVP: rules can suggest or auto-draft; every delivery still needs a human
approval. ``auto_publish`` stays disabled until the owner signs off (Phase 2)."""

from __future__ import annotations

import uuid
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.core.errors import Conflict
from app.domain.states import AutomationMode, ClaimStatus, StoryState
from app.models import AutomationRule, Claim, Draft, Source, SourceItem, Story, StoryItem
from app.models.base import utcnow


def evaluate(db: Session, rule: AutomationRule, story: Story) -> dict:
    reasons = []
    if story.category != rule.category:
        reasons.append(f"category {story.category} != {rule.category}")
    if rule.sport_id and story.sport_id != rule.sport_id:
        reasons.append("sport mismatch")
    if story.state != StoryState.verified:
        reasons.append(f"story is {story.state}")
    th = rule.thresholds or {}
    claims = list(db.scalars(select(Claim).where(Claim.story_id == story.id)))
    verified = [c for c in claims if c.status == ClaimStatus.verified]
    if len(verified) < int(th.get("min_verified_claims", 1)):
        reasons.append("not enough verified claims")
    if any(c.status in (ClaimStatus.rumor, ClaimStatus.disputed) for c in claims):
        reasons.append("contains rumour or disputed claims")
    if th.get("min_confidence") and any(c.confidence < float(th["min_confidence"]) for c in verified):
        reasons.append("claim confidence below threshold")
    sources = db.execute(select(Source.id, Source.tier).join(SourceItem, SourceItem.source_id == Source.id)
                         .join(StoryItem, StoryItem.item_id == SourceItem.id)
                         .where(StoryItem.story_id == story.id)).all()
    if rule.allowed_source_ids and not {str(s.id) for s in sources} <= {str(x) for x in rule.allowed_source_ids}:
        reasons.append("uses sources outside the rule's allowlist")
    if th.get("max_source_tier") and min((s.tier for s in sources), default=9) > int(th["max_source_tier"]):
        reasons.append("no source at the required tier")
    per_day = int((rule.quotas or {}).get("per_day", 0))
    if per_day:
        used = len(list(db.scalars(select(Draft.id).join(Story, Story.id == Draft.story_id).where(
            Story.category == rule.category, Draft.author_id.is_(None),
            Draft.created_at >= utcnow() - timedelta(days=1)))))
        if used >= per_day:
            reasons.append("daily quota reached")
    return {"story_id": str(story.id), "title": story.title, "qualifies": not reasons, "reasons": reasons}


def simulate(db: Session, rule: AutomationRule, hours: int = 48) -> dict:
    stories = db.scalars(select(Story).where(Story.created_at >= utcnow() - timedelta(hours=hours)))
    results = [evaluate(db, rule, s) for s in stories]
    return {"rule_id": str(rule.id), "rule_version": rule.version, "mode": rule.mode, "dry_run": True,
            "would_act_on": [r for r in results if r["qualifies"]],
            "skipped": [r for r in results if not r["qualifies"]],
            "note": "Simulation only. MVP deliveries always require human approval."}


def check_mode_allowed(mode: str) -> None:
    if mode == AutomationMode.auto_publish and not settings.automation_auto_publish_enabled:
        raise Conflict("Auto-publish is disabled until owner sign-off and successful dry runs.",
                       code="AUTO_PUBLISH_DISABLED")


def apply_rules_to_story(db: Session, story_id: uuid.UUID) -> list[uuid.UUID]:
    """After verification: auto-draft for enabled rules. Never publishes."""
    from app.services.editorial import create_draft
    from app.workers.registry import create_job, emit

    story = db.get(Story, story_id)
    if not story or story.state != StoryState.verified:
        return []
    if db.scalar(select(Draft.id).where(Draft.story_id == story.id)):
        return []
    created = []
    for rule in db.scalars(select(AutomationRule).where(AutomationRule.enabled.is_(True),
                                                        AutomationRule.mode.in_([AutomationMode.auto_draft,
                                                                                 AutomationMode.auto_publish]))):
        if rule.effective_at and rule.effective_at > utcnow():
            continue
        if not evaluate(db, rule, story)["qualifies"]:
            continue
        from app.models import Template

        tmpl = db.scalar(select(Template).where(Template.category == rule.category))
        draft = create_draft(db, story, category=rule.category, language="en",
                             platforms=rule.platforms or ["x", "instagram", "facebook"],
                             template_id=tmpl.id if tmpl else None, author_id=None)
        job = create_job(db, "generate", entity_type="draft", entity_id=draft.id)
        emit(db, "draft.generate", {"job_id": job.id, "draft_id": draft.id, "rule_id": rule.id})
        created.append(draft.id)
        break
    return created
