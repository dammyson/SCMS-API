"""Drafts, AI generation, revisions, review and approvals."""

from __future__ import annotations

import uuid
from typing import Any

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.ai.llm import LLMError, get_llm
from app.ai.prompts import GENERATE_PROMPT_VERSION, GENERATE_SCHEMA, GENERATE_SYSTEM, generate_user_prompt
from app.config import settings
from app.core.audit import audit
from app.core.errors import Conflict, Forbidden, NotFound, ValidationFailed, version_conflict
from app.core.security import content_hash
from app.domain.states import (
    REVISION_TRANSITIONS,
    UNSENT_DELIVERY_STATES,
    ClaimStatus,
    Decision,
    DeliveryState,
    RevisionState,
    StoryState,
    check_transition,
)
from app.models import (
    AIRun,
    Approval,
    Asset,
    BrandSettings,
    Claim,
    ClaimEvidence,
    Draft,
    PublishJob,
    Revision,
    Source,
    SourceItem,
    Story,
    StoryItem,
    Template,
    Variant,
)
from app.models.base import utcnow
from app.services.policy import validate_revision


class _GenClaim(BaseModel):
    claim_id: str
    evidence_ids: list[str] = Field(default_factory=list)


class _GenVariant(BaseModel):
    platform: str
    caption: str
    alt_text: str = ""


class GenerationOutput(BaseModel):
    headline: str = Field(min_length=3, max_length=200)
    category: str
    claims: list[_GenClaim]
    variants: list[_GenVariant]
    warnings: list[str] = Field(default_factory=list)


def get_brand(db: Session) -> BrandSettings:
    brand = db.scalar(select(BrandSettings).limit(1))
    if not brand:
        brand = BrandSettings()
        db.add(brand)
        db.flush()
    return brand


def usable_claims(db: Session, story_id: uuid.UUID) -> list[Claim]:
    """Verified claims plus rumours an editor explicitly decided to run with a rumour label."""
    claims = db.scalars(select(Claim).where(Claim.story_id == story_id))
    return [c for c in claims if c.status == ClaimStatus.verified
            or (c.status == ClaimStatus.rumor and c.decided_by and c.label == "rumor")]


ROUNDUP_CLAIM_TYPES = ("score", "fixture")


def build_roundup(db: Session, story_ids: list[uuid.UUID], title: str | None, user_id: uuid.UUID) -> Story:
    """Create a roundup story from several games without changing them.

    Each game's usable score (or, failing that, fixture) claim is copied with its evidence, keeping
    its verification status and timestamp, so the roundup post is held to the same fact checks as a
    single-game post: every number must be backed by one of these claims.
    """
    picked: list[tuple[Story, Claim]] = []
    skipped: list[str] = []
    for sid in story_ids:
        story = db.get(Story, sid)
        if not story or story.state in (StoryState.rejected, StoryState.merged):
            raise ValidationFailed("One of the chosen stories no longer exists or was rejected.",
                                   code="ROUNDUP_STORY_INVALID")
        claims = usable_claims(db, sid)
        best = next((c for t in ROUNDUP_CLAIM_TYPES for c in claims if c.claim_type == t), None)
        if best:
            picked.append((story, best))
        else:
            skipped.append(story.title)
    if len(picked) < 2:
        raise ValidationFailed(
            "A roundup needs at least two games with a verified score or fixture."
            + (f" Without one: {', '.join(skipped[:5])}." if skipped else ""),
            code="ROUNDUP_TOO_FEW")
    kind = "Results" if all(c.claim_type == "score" for _, c in picked) else "Fixtures"
    leagues = {s.league_id for s, _ in picked}
    sports = {s.sport_id for s, _ in picked}
    roundup = Story(
        title=(title or f"{kind} roundup: {len(picked)} games")[:200], category="result",
        sport_id=sports.pop() if len(sports) == 1 else None,
        league_id=leagues.pop() if len(leagues) == 1 else None,
        state=StoryState.verified, priority=max(s.priority for s, _ in picked),
        entities={"roundup_of": [str(s.id) for s, _ in picked], "skipped": skipped},
    )
    db.add(roundup)
    db.flush()
    items: set[uuid.UUID] = set()
    for i, (_story, c) in enumerate(picked, 1):
        copy = Claim(story_id=roundup.id, fact_key=f"game{i}.{c.fact_key}"[:128], claim_type=c.claim_type,
                     value_json=dict(c.value_json), status=c.status, confidence=c.confidence, valid_at=c.valid_at,
                     contradiction=False, is_opinion=c.is_opinion, label=c.label, decided_by=c.decided_by,
                     decision_reason=c.decision_reason)
        copy.evidence = [ClaimEvidence(item_id=e.item_id, excerpt_locator=dict(e.excerpt_locator or {}),
                                       independence_group=e.independence_group, value_json=dict(e.value_json or {}),
                                       contradicts=e.contradicts, source_tier=e.source_tier)
                         for e in c.evidence]
        db.add(copy)
        items |= {e.item_id for e in c.evidence}
    for item_id in items:
        db.add(StoryItem(story_id=roundup.id, item_id=item_id, added_by=user_id, method="manual"))
    db.flush()
    return roundup


def attribution_for(db: Session, story_id: uuid.UUID, claims: list[Claim]) -> str | None:
    item_ids = {e.item_id for c in claims for e in c.evidence}
    if not item_ids:
        return None
    names = sorted({(it.rights or {}).get("attribution") or src.name for it, src in db.execute(
        select(SourceItem, Source).join(Source, Source.id == SourceItem.source_id)
        .where(SourceItem.id.in_(item_ids))).all()})
    return "; ".join(names)[:300]


def _generation_context(db: Session, draft: Draft) -> tuple[Story, list[Claim], dict[str, Any], list[dict]]:
    story = db.get(Story, draft.story_id)
    claims = usable_claims(db, story.id)
    if not claims:
        raise ValidationFailed("Story has no verified claims to write from.", code="NO_VERIFIED_CLAIMS")
    brand = get_brand(db)

    # Only permitted facts and evidence go to the model; excerpts only when rights allow it.
    claim_payload = [{"claim_id": str(c.id), "fact_key": c.fact_key, "claim_type": c.claim_type,
                      "value": c.value_json, "label": c.label,
                      "evidence_ids": [str(e.id) for e in c.evidence if not e.contradicts]} for c in claims]
    ctx_items = db.execute(
        select(SourceItem).join(StoryItem, StoryItem.item_id == SourceItem.id)
        .where(StoryItem.story_id == story.id)).scalars().all()
    source_context = [{"headline": i.headline} for i in ctx_items if (i.rights or {}).get("allow_model_input")]
    ctx = {"category": draft.category, "language": draft.language, "platforms": draft.platforms,
           "claims": claim_payload, "brand_name": brand.name, "rumor_label": brand.rumor_label,
           "developing_label": brand.developing_label, "source_context": source_context,
           "story_title": story.title}
    if (story.entities or {}).get("roundup_of"):
        ctx["roundup_games"] = len(claims)
    return story, claims, ctx, claim_payload


def _run_model(db: Session, story: Story, ctx: dict, claim_payload: list[dict], job_id: uuid.UUID | None,
               purpose: str = "generate") -> tuple[GenerationOutput, Any, AIRun]:
    """One model call, recorded as an AIRun; the output is schema-checked before anything uses it."""
    llm = get_llm()
    run = AIRun(story_id=story.id, job_id=job_id, purpose=purpose, provider=llm.name, model=llm.model,
                prompt_version=GENERATE_PROMPT_VERSION,
                input_evidence_ids=sorted({e for c in claim_payload for e in c["evidence_ids"]}),
                started_at=utcnow())
    db.add(run)
    db.flush()
    try:
        res = llm.generate_json(purpose="generate", system=GENERATE_SYSTEM, user=generate_user_prompt(ctx),
                                schema=GENERATE_SCHEMA, context=ctx)
        out = GenerationOutput.model_validate(res.data)
    except LLMError as e:
        run.state, run.safe_error, run.ended_at = "failed", e.code, utcnow()
        db.commit()  # keep the AI run record
        raise
    except ValidationError as e:
        run.state, run.safe_error, run.ended_at = "failed", "SCHEMA_INVALID", utcnow()
        db.commit()
        raise ValidationFailed("Model output failed schema validation.", code="GENERATION_SCHEMA_INVALID") from e
    run.model, run.input_tokens, run.output_tokens = res.model, res.input_tokens, res.output_tokens
    run.estimated_cost = res.estimated_cost
    return out, res, run


def generate_revision(db: Session, draft_id: uuid.UUID, job_id: uuid.UUID | None = None) -> dict[str, Any]:
    draft = db.get(Draft, draft_id)
    if not draft:
        raise NotFound("Draft not found.")
    story, claims, ctx, claim_payload = _generation_context(db, draft)
    out, res, run = _run_model(db, story, ctx, claim_payload, job_id)

    attribution = attribution_for(db, story.id, claims)
    tmpl_version_id = None
    if draft.template_id:
        tmpl = db.get(Template, draft.template_id)
        if tmpl and tmpl.versions:
            tmpl_version_id = tmpl.versions[-1].id
    variants = [{"platform": v.platform, "caption": v.caption, "alt_text": v.alt_text,
                 "attribution": attribution, "media_asset_ids": [], "template_version_id": tmpl_version_id}
                for v in out.variants if v.platform in draft.platforms]
    labels = sorted({"rumor" for c in claims if c.status == ClaimStatus.rumor}
                    | ({"developing"} if story.is_developing else set()))
    rev = _new_revision(db, draft, headline=out.headline, body=None, labels=labels,
                        claim_refs=[c.model_dump() for c in out.claims], variants=variants,
                        author_id=None, generated=True, model=res.model, prompt_version=GENERATE_PROMPT_VERSION,
                        ai_run_id=run.id)
    run.output_revision_id = rev.id
    run.checks = {"validation_ok": rev.validation["ok"], "warnings": out.warnings,
                  "issues": [i["code"] for i in rev.validation["issues"]]}
    run.state, run.ended_at = "succeeded", utcnow()
    result = {"draft_id": draft.id, "revision_id": rev.id, "validation_ok": rev.validation["ok"]}
    from app.render import studio

    if draft.automation_rule_id and studio.available():
        # automated drafts get the app's own card designs, drawn as Studio draws them
        from app.workers.registry import create_job, emit

        job = create_job(db, "render", entity_type="revision", entity_id=rev.id)
        emit(db, "revision.automated_card", {"job_id": job.id, "revision_id": rev.id})
        result["render_job_id"] = job.id
    elif tmpl_version_id:
        from app.services.rendering import auto_fields, enqueue_render

        fields = auto_fields(db, rev)
        if fields is not None:
            render_job = enqueue_render(db, rev, tmpl_version_id, fields, [], None, requested_by=None)
            result["render_job_id"] = render_job.id
    return result


def regenerate_field(db: Session, draft: Draft, field: str, user_id: uuid.UUID) -> Revision:
    """Fresh AI wording for one field ("headline" or "caption:<platform>") from the verified facts.

    Everything else on the current revision (other captions, alt text, media, attribution) is kept;
    the result is a new revision by the requesting user, checked by policy like any other.
    """
    current = draft.revisions[-1] if draft.revisions else None
    if not current:
        raise Conflict("This draft has no revision yet.", code="INVALID_STATE")
    if current.state != RevisionState.draft:
        raise Conflict(f"Revision {current.number} is {current.state}; it can't be changed.", code="INVALID_STATE")
    platform = None
    if field.startswith("caption:"):
        platform = field.split(":", 1)[1]
        if platform not in draft.platforms or not any(v.platform == platform for v in current.variants):
            raise ValidationFailed(f"{platform} is not part of this draft.", code="PLATFORM_INVALID")
    elif field != "headline":
        raise ValidationFailed("Choose the headline or a platform caption.", code="FIELD_INVALID")

    story, _claims, ctx, claim_payload = _generation_context(db, draft)
    old_text = current.headline if platform is None else next(v.caption for v in current.variants
                                                                if v.platform == platform)
    ctx["rewrite"] = {"field": field, "current_text": old_text}
    out, res, run = _run_model(db, story, ctx, claim_payload, None, purpose="regenerate")

    headline = current.headline
    variants = [{"platform": v.platform, "caption": v.caption, "alt_text": v.alt_text,
                 "attribution": v.attribution, "media_asset_ids": v.media_asset_ids,
                 "template_version_id": v.template_version_id} for v in current.variants]
    if platform is None:
        headline = out.headline
    else:
        fresh = next((v for v in out.variants if v.platform == platform), None)
        if not fresh:
            run.state, run.safe_error, run.ended_at = "failed", "NO_VARIANT", utcnow()
            db.commit()
            raise ValidationFailed(f"The writer returned no {platform} caption. Try again.", code="NO_VARIANT")
        for v in variants:
            if v["platform"] == platform:
                v["caption"] = fresh.caption
    refs = {r["claim_id"]: r for r in (current.claim_refs or [])}
    for c in out.claims:
        refs.setdefault(c.claim_id, c.model_dump())
    rev = _new_revision(db, draft, headline=headline, body=current.body, labels=list(current.labels or []),
                        claim_refs=list(refs.values()), variants=variants, author_id=user_id, generated=True,
                        model=res.model, prompt_version=GENERATE_PROMPT_VERSION, ai_run_id=run.id)
    run.output_revision_id = rev.id
    run.checks = {"field": field, "validation_ok": rev.validation["ok"],
                  "issues": [i["code"] for i in rev.validation["issues"]]}
    run.state, run.ended_at = "succeeded", utcnow()
    audit(db, actor_id=user_id, action="revision.regenerated", entity_type="revision", entity_id=rev.id,
          summary={"field": field, "from_revision": current.number})
    return rev


def _new_revision(db: Session, draft: Draft, *, headline: str, body: str | None, labels: list[str],
                  claim_refs: list[dict], variants: list[dict], author_id: uuid.UUID | None, generated: bool,
                  model: str | None = None, prompt_version: str | None = None,
                  ai_run_id: uuid.UUID | None = None) -> Revision:
    number = (db.scalar(select(func.max(Revision.number)).where(Revision.draft_id == draft.id)) or 0) + 1
    rev = Revision(draft_id=draft.id, number=number, headline=headline.strip(), body=body, labels=labels,
                   claim_refs=claim_refs, generated=generated, model=model, prompt_version=prompt_version,
                   ai_run_id=ai_run_id, author_id=author_id)
    rev.draft = draft
    for v in variants:
        rev.variants.append(Variant(
            platform=v["platform"], caption=v["caption"].strip(), alt_text=v.get("alt_text"),
            attribution=v.get("attribution"), media_asset_ids=[str(a) for a in v.get("media_asset_ids") or []],
            template_version_id=v.get("template_version_id")))
    db.add(rev)
    db.flush()
    rev.validation = validate_revision(db, rev).as_dict()
    draft.latest_revision_no = number
    draft.version += 1
    # a newer revision supersedes older ones that were never approved
    for old in db.scalars(select(Revision).where(Revision.draft_id == draft.id, Revision.id != rev.id,
                                                 Revision.state.in_([RevisionState.draft,
                                                                     RevisionState.changes_requested]))):
        old.state, old.superseded_by_id = RevisionState.superseded, rev.id
    return rev


def create_draft(db: Session, story: Story, *, category: str, language: str, platforms: list[str],
                 template_id: uuid.UUID | None, author_id: uuid.UUID | None) -> Draft:
    if story.state not in (StoryState.verified,):
        raise Conflict(f"Story must be verified before drafting (is {story.state}).", code="STORY_NOT_VERIFIED")
    if template_id and not db.get(Template, template_id):
        raise NotFound("Template not found.")
    draft = Draft(story_id=story.id, category=category, language=language, platforms=platforms,
                  template_id=template_id, author_id=author_id)
    db.add(draft)
    db.flush()
    return draft


def save_revision(db: Session, draft: Draft, data: dict, author_id: uuid.UUID) -> Revision:
    if data["expected_version"] != draft.version:
        raise version_conflict("Draft")
    for v in data["variants"]:
        if v["platform"] not in draft.platforms:
            raise ValidationFailed(f"Platform {v['platform']} is not part of this draft.")
    story_claims = {str(cid) for cid in db.scalars(select(Claim.id).where(Claim.story_id == draft.story_id))}
    for ref in data["claim_refs"]:
        if str(ref["claim_id"]) not in story_claims:
            raise ValidationFailed("Claim reference is not part of this story.", code="CLAIM_MISSING")
    return _new_revision(
        db, draft, headline=data["headline"], body=data.get("body"), labels=data.get("labels") or [],
        claim_refs=[{"claim_id": str(r["claim_id"]), "evidence_ids": [str(e) for e in r["evidence_ids"]]}
                    for r in data["claim_refs"]],
        variants=data["variants"], author_id=author_id, generated=False)


def compute_revision_hash(db: Session, rev: Revision) -> str:
    variants = []
    for v in sorted(rev.variants, key=lambda x: x.platform):
        media = []
        for aid in v.media_asset_ids or []:
            a = db.get(Asset, uuid.UUID(str(aid)))
            media.append({"id": str(aid), "hash": a.hash if a else None})
        variants.append({"platform": v.platform, "caption": v.caption, "alt_text": v.alt_text,
                         "attribution": v.attribution, "media": media})
    return content_hash({"revision_id": str(rev.id), "headline": rev.headline, "body": rev.body,
                         "labels": sorted(rev.labels or []), "claim_refs": rev.claim_refs, "variants": variants})


def submit_revision(db: Session, rev: Revision, actor_id: uuid.UUID) -> Revision:
    check_transition(REVISION_TRANSITIONS, "revision", rev.state, RevisionState.in_review)
    report = validate_revision(db, rev)
    rev.validation = report.as_dict()
    if not report.ok:
        raise ValidationFailed("Revision fails policy checks.", code="REVISION_INVALID",
                               details=[i.as_dict() for i in report.issues if i.severity == "block"])
    rev.content_hash = compute_revision_hash(db, rev)
    rev.state, rev.submitted_at = RevisionState.in_review, utcnow()
    audit(db, actor_id=actor_id, action="revision.submitted", entity_type="revision", entity_id=rev.id,
          summary={"content_hash": rev.content_hash, "number": rev.number})
    return rev


def decide(db: Session, rev: Revision, *, approver_id: uuid.UUID, decision: str, reason: str | None,
           expected_content_hash: str | None) -> Approval:
    if rev.state != RevisionState.in_review:
        raise Conflict(f"Revision is {rev.state}, not in review.", code="INVALID_STATE")
    if expected_content_hash and expected_content_hash != rev.content_hash:
        raise Conflict("Revision content changed since you loaded it.", code="VERSION_CONFLICT")
    if not settings.allow_self_approval and rev.author_id == approver_id:
        raise Forbidden("You cannot approve your own revision.", code="SELF_APPROVAL")
    if decision in (Decision.reject, Decision.request_changes) and not (reason or "").strip():
        raise ValidationFailed("A reason is required.", code="REASON_REQUIRED")
    if decision == Decision.approve:
        report = validate_revision(db, rev)
        rev.validation = report.as_dict()
        if not report.ok:
            raise Conflict("Revision fails policy checks and cannot be approved.", code="REVISION_INVALID",
                           details=[i.as_dict() for i in report.issues if i.severity == "block"])
        if compute_revision_hash(db, rev) != rev.content_hash:
            raise Conflict("Revision content no longer matches its submitted hash.", code="HASH_MISMATCH")
    target = {Decision.approve: RevisionState.approved, Decision.reject: RevisionState.rejected,
              Decision.request_changes: RevisionState.changes_requested}[Decision(decision)]
    check_transition(REVISION_TRANSITIONS, "revision", rev.state, target)
    rev.state = target
    approval = Approval(revision_id=rev.id, approver_id=approver_id, decision=decision, reason=reason,
                        approved_content_hash=rev.content_hash if decision == Decision.approve else None)
    db.add(approval)
    if decision == Decision.approve:
        _supersede_older(db, rev, approver_id)
    audit(db, actor_id=approver_id, action=f"revision.{decision}", entity_type="revision", entity_id=rev.id,
          summary={"content_hash": rev.content_hash, "reason": reason})
    return approval


def _supersede_older(db: Session, rev: Revision, actor_id: uuid.UUID) -> None:
    """A newly approved revision supersedes older ones; their unsent deliveries are cancelled."""
    older = db.scalars(select(Revision).where(
        Revision.draft_id == rev.draft_id, Revision.id != rev.id, Revision.number < rev.number,
        Revision.state.in_([RevisionState.approved, RevisionState.in_review]))).all()
    for o in older:
        o.state, o.superseded_by_id = RevisionState.superseded, rev.id
        for job in db.scalars(select(PublishJob).where(PublishJob.revision_id == o.id,
                                                       PublishJob.state.in_(list(UNSENT_DELIVERY_STATES)))):
            job.state, job.error_code = DeliveryState.cancelled, "SUPERSEDED"
            job.version += 1
            audit(db, actor_id=actor_id, action="publish_job.cancelled", entity_type="publish_job",
                  entity_id=job.id, summary={"reason": "superseded", "by_revision": str(rev.id)})


def current_approval(db: Session, rev: Revision) -> Approval | None:
    return db.scalar(select(Approval).where(Approval.revision_id == rev.id)
                     .order_by(Approval.reviewed_at.desc()).limit(1))
