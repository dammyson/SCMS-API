"""Automation rules: turn verified stories into posts without a person in the loop.

Per rule, ``mode`` picks how far a story travels on its own:

* ``auto_draft``   – the AI writes the draft and submits it; a person approves it (review queue).
* ``auto_publish`` – the draft is also approved by the system "Automation" user and scheduled on
  every active account for the rule's platforms. ``quotas.hold_minutes`` (default 30) delays the
  post so it can be cancelled or edited; 0 posts at once. ``quotas.min_gap_minutes`` spaces
  automated posts on the same account.

Two switches gate auto-publishing: ``AUTOMATION_AUTO_PUBLISH_ENABLED`` (server ceiling, .env) and
the ``autopost`` system flag (the owner's on/off switch in the app). With either off, auto_publish
rules behave like auto_draft. Turning the switch off also cancels automated posts still on hold.
The global publishing pause still stops every send."""

from __future__ import annotations

import uuid
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.core.audit import audit
from app.core.errors import AppError, Conflict
from app.core.flags import get_flag, set_flag
from app.core.logging import get_logger
from app.domain.states import (
    UNSENT_DELIVERY_STATES,
    AccountStatus,
    AutomationMode,
    ClaimStatus,
    DeliveryState,
    RevisionState,
    SourceKind,
    StoryState,
    UserStatus,
)
from app.models import (
    AutomationRule,
    Claim,
    Draft,
    PublishJob,
    Revision,
    SocialAccount,
    Source,
    SourceItem,
    Story,
    StoryItem,
    User,
)
from app.models.base import utcnow

log = get_logger(__name__)

AUTOPOST = "autopost"
SYSTEM_EMAIL = "automation@system.local"
DEFAULT_HOLD_MINUTES = 30


# --- switch & system user ----------------------------------------------------------------------

def autopost_state(db: Session) -> dict:
    f = get_flag(db, AUTOPOST)
    return {"enabled": bool(f.get("enabled")), "server_allows": settings.automation_auto_publish_enabled,
            "changed_by": f.get("by"), "changed_at": f.get("at"), "reason": f.get("reason")}


def autopost_active(db: Session) -> bool:
    return settings.automation_auto_publish_enabled and bool(get_flag(db, AUTOPOST).get("enabled"))


def system_user(db: Session) -> User:
    """The non-login "Automation" user that automated approvals and deliveries are recorded under."""
    u = db.scalar(select(User).where(User.email == SYSTEM_EMAIL))
    if not u:
        u = User(email=SYSTEM_EMAIL, name="Automation", status=UserStatus.disabled, password_hash=None)
        db.add(u)
        db.flush()
    return u


def pending_automated_jobs(db: Session) -> list[PublishJob]:
    bot = db.scalar(select(User.id).where(User.email == SYSTEM_EMAIL))
    if not bot:
        return []
    return list(db.scalars(select(PublishJob).where(PublishJob.created_by == bot,
                                                    PublishJob.state.in_(list(UNSENT_DELIVERY_STATES)))))


def set_autopost(db: Session, *, enabled: bool, actor_id: uuid.UUID, reason: str | None) -> dict:
    if enabled and not settings.automation_auto_publish_enabled:
        raise Conflict("This server does not allow auto-publishing (AUTOMATION_AUTO_PUBLISH_ENABLED=false).",
                       code="AUTO_PUBLISH_DISABLED")
    set_flag(db, AUTOPOST, {"enabled": enabled, "by": str(actor_id), "at": utcnow().isoformat(), "reason": reason})
    cancelled = 0
    if not enabled:
        from app.services.publishing import cancel

        for job in pending_automated_jobs(db):
            cancel(db, job, actor_id, "auto-posting switched off")
            cancelled += 1
    audit(db, actor_id=actor_id, action="automation.autopost_" + ("enabled" if enabled else "disabled"),
          entity_type="system_flag", entity_id=None, summary={"reason": reason, "cancelled_jobs": cancelled})
    return {**autopost_state(db), "cancelled_jobs": cancelled}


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
            "note": "Simulation only: nothing was drafted or posted."}


def check_mode_allowed(mode: str) -> None:
    if mode == AutomationMode.auto_publish and not settings.automation_auto_publish_enabled:
        raise Conflict("Auto-publish is disabled until owner sign-off and successful dry runs.",
                       code="AUTO_PUBLISH_DISABLED")


def apply_rules_to_story(db: Session, story_id: uuid.UUID) -> list[uuid.UUID]:
    """After verification: create an AI draft for the first enabled rule the story qualifies for.
    Submitting, approving and scheduling happen later in :func:`advance`, once the draft exists."""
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

        # the SportFlux design of the category when there is one (slugs sf_*), else the classic one
        tmpl = db.scalar(select(Template).where(Template.category == rule.category)
                         .order_by(Template.slug.startswith("sf_", autoescape=True).desc(), Template.slug))
        draft = create_draft(db, story, category=rule.category, language="en",
                             platforms=rule.platforms or ["x", "instagram", "facebook"],
                             template_id=tmpl.id if tmpl else None, author_id=None)
        draft.automation_rule_id = rule.id
        job = create_job(db, "generate", entity_type="draft", entity_id=draft.id)
        emit(db, "draft.generate", {"job_id": job.id, "draft_id": draft.id, "rule_id": rule.id})
        created.append(draft.id)
        break
    return created


# --- advance an automated draft --------------------------------------------------------------

def _int(d: dict, key: str, default: int) -> int:
    try:
        return max(0, int((d or {}).get(key, default)))
    except (TypeError, ValueError):
        return default


def story_has_x_content(db: Session, story_id: uuid.UUID) -> bool:
    return db.scalar(select(SourceItem.id).join(StoryItem, StoryItem.item_id == SourceItem.id)
                     .join(Source, Source.id == SourceItem.source_id)
                     .where(StoryItem.story_id == story_id, Source.kind == SourceKind.x).limit(1)) is not None


def hold_draft(db: Session, draft_id: uuid.UUID, reason: str) -> dict:
    """Leave an automated draft for a person (e.g. its card couldn't be drawn)."""
    draft = db.get(Draft, draft_id)
    if not draft or not draft.automation_rule_id:
        return {"skipped": "not an automated draft"}
    rule = db.get(AutomationRule, draft.automation_rule_id)
    rev = draft.revisions[-1] if draft.revisions else None
    return _hold(db, rule, draft, rev, reason)


def _hold(db: Session, rule: AutomationRule, draft: Draft, rev: Revision, reason: str) -> dict:
    audit(db, actor_id=None, action="automation.held", entity_type="draft", entity_id=draft.id,
          summary={"rule_id": str(rule.id), "revision_id": str(rev.id) if rev else None, "reason": reason})
    return {"draft_id": str(draft.id), "outcome": "held", "reason": reason}


def _slot(db: Session, account: SocialAccount, base, gap_minutes: int, bot_id: uuid.UUID):
    """First time at/after ``base`` that keeps ``gap_minutes`` from other automated posts on the account."""
    if not gap_minutes:
        return base
    last = db.scalar(select(PublishJob.scheduled_at).where(
        PublishJob.account_id == account.id, PublishJob.created_by == bot_id,
        PublishJob.state != DeliveryState.cancelled).order_by(PublishJob.scheduled_at.desc()).limit(1))
    if last is None:
        return base
    if last.tzinfo is None:  # sqlite drops tzinfo
        last = last.replace(tzinfo=base.tzinfo)
    return max(base, last + timedelta(minutes=gap_minutes))


def advance(db: Session, draft_id: uuid.UUID) -> dict:
    """Move a rule-created draft as far as its rule allows: submit → (approve → schedule).

    Runs after generation (or after the card render, when the draft has a template). Anything
    unexpected leaves the draft where it is for a person, with an ``automation.held`` audit event."""
    from app.services.editorial import decide, submit_revision
    from app.services.policy import validate_revision
    from app.services.publishing import create_jobs

    draft = db.get(Draft, draft_id)
    if not draft or not draft.automation_rule_id:
        return {"skipped": "not an automated draft"}
    rule = db.get(AutomationRule, draft.automation_rule_id)
    if not rule or not rule.enabled or rule.mode not in (AutomationMode.auto_draft, AutomationMode.auto_publish):
        return {"skipped": "rule is off"}
    rev = draft.revisions[-1] if draft.revisions else None
    if not rev or rev.state != RevisionState.draft or rev.author_id is not None:
        return {"skipped": "latest revision is not an untouched generated draft"}
    story = db.get(Story, draft.story_id)
    if not story or story.state != StoryState.verified:
        return _hold(db, rule, draft, rev, f"story is {story.state if story else 'missing'}")
    report = validate_revision(db, rev)
    rev.validation = report.as_dict()
    if not report.ok:
        codes = sorted({i.code for i in report.issues if i.severity == "block"})
        return _hold(db, rule, draft, rev, "fails policy checks: " + ", ".join(codes))

    bot = system_user(db)
    try:
        submit_revision(db, rev, bot.id)
    except AppError as e:
        return _hold(db, rule, draft, rev, f"submit failed: {e}")
    if rule.mode != AutomationMode.auto_publish:
        return {"draft_id": str(draft.id), "revision_id": str(rev.id), "outcome": "in_review"}
    if story_has_x_content(db, story.id):
        # content discovered on X is never published without a person's approval
        audit(db, actor_id=None, action="automation.queued_for_review", entity_type="draft", entity_id=draft.id,
              summary={"rule_id": str(rule.id), "reason": "story includes posts discovered on X"})
        return {"draft_id": str(draft.id), "revision_id": str(rev.id), "outcome": "in_review",
                "reason": "story includes posts discovered on X"}
    if not autopost_active(db):
        audit(db, actor_id=None, action="automation.queued_for_review", entity_type="draft", entity_id=draft.id,
              summary={"rule_id": str(rule.id), "reason": "auto-posting is switched off"})
        return {"draft_id": str(draft.id), "revision_id": str(rev.id), "outcome": "in_review",
                "reason": "auto-posting is switched off"}

    accounts = [a for a in db.scalars(select(SocialAccount).where(
        SocialAccount.env == settings.env, SocialAccount.status == AccountStatus.active,
        SocialAccount.platform.in_(list(draft.platforms or []))).order_by(SocialAccount.created_at))
        if any(v.platform == a.platform for v in rev.variants)]
    if not accounts:
        return _hold(db, rule, draft, rev, "no active account for the rule's platforms")

    try:
        decide(db, rev, approver_id=bot.id, decision="approve",
               reason=f"Auto-approved by rule '{rule.name}' v{rule.version}", expected_content_hash=rev.content_hash)
    except AppError as e:
        return _hold(db, rule, draft, rev, f"auto-approval failed: {e}")
    hold = _int(rule.quotas, "hold_minutes", DEFAULT_HOLD_MINUTES)
    gap = _int(rule.quotas, "min_gap_minutes", 0)
    base = utcnow() + timedelta(minutes=hold)
    jobs = []
    for acct in accounts:
        when = _slot(db, acct, base, gap, bot.id)
        try:
            with db.begin_nested():  # one account failing must not undo the others
                _, resp = create_jobs(db, user_id=bot.id, revision_id=rev.id, account_ids=[acct.id],
                                      scheduled_at=when, idempotency_key=f"auto:{rev.id}:{acct.id}")
        except AppError as e:
            log.warning("automation_schedule_failed",
                        extra={"draft_id": str(draft.id), "account_id": str(acct.id), "error": str(e)})
            audit(db, actor_id=None, action="automation.schedule_failed", entity_type="draft", entity_id=draft.id,
                  summary={"rule_id": str(rule.id), "account_id": str(acct.id), "error": str(e)[:300]})
            continue
        jobs.extend(resp["jobs"])
    audit(db, actor_id=None, action="automation.scheduled", entity_type="draft", entity_id=draft.id,
          summary={"rule_id": str(rule.id), "rule_version": rule.version, "revision_id": str(rev.id),
                   "hold_minutes": hold, "jobs": [j["id"] for j in jobs]})
    return {"draft_id": str(draft.id), "revision_id": str(rev.id), "outcome": "scheduled", "jobs": jobs}
