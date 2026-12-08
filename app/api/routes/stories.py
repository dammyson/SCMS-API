from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select

from app.api.deps import DB, get_or_404, require
from app.core.audit import audit
from app.core.errors import Conflict, NotFound, ValidationFailed, version_conflict
from app.core.pagination import paginate
from app.core.rbac import P
from app.domain.states import STORY_TRANSITIONS, ClaimStatus, ItemStatus, StoryState, check_transition
from app.models import Claim, ClaimEvidence, Draft, SourceItem, Story, StoryItem, User
from app.schemas import (
    ClaimOut,
    ClaimPatch,
    CorrectionIn,
    CorrectionOut,
    DraftCreated,
    DraftIn,
    JobAccepted,
    MergeIn,
    Page,
    RoundupIn,
    SourceItemOut,
    SplitIn,
    StoryDetail,
    StoryIn,
    StoryOut,
    StoryPatch,
)
from app.services import editorial, publishing
from app.services.clustering import category_for
from app.services.verification import recompute_story_state, verify_claim
from app.workers.registry import create_job, emit, relay_after_commit

router = APIRouter(tags=["stories"])


def _detail(db, story: Story) -> StoryDetail:
    items = db.scalars(select(SourceItem).join(StoryItem, StoryItem.item_id == SourceItem.id)
                       .where(StoryItem.story_id == story.id).order_by(SourceItem.fetched_at)).all()
    claims = db.scalars(select(Claim).where(Claim.story_id == story.id).order_by(Claim.fact_key)).all()
    drafts = db.scalars(select(Draft.id).where(Draft.story_id == story.id)).all()
    base = StoryOut.model_validate(story).model_dump()
    return StoryDetail(**base, items=[SourceItemOut.model_validate(i) for i in items],
                       claims=[ClaimOut.model_validate(c) for c in claims], drafts=list(drafts))


@router.get("/stories", response_model=Page[StoryOut])
def list_stories(db: DB, _: Annotated[User, Depends(require(P.stories_read))], limit: int | None = None,
                 cursor: str | None = None, state: str | None = None, sport_id: uuid.UUID | None = None,
                 category: str | None = None, assignee_id: uuid.UUID | None = None,
                 q: str | None = Query(default=None, max_length=200)):
    stmt = select(Story)
    if state:
        stmt = stmt.where(Story.state == state)
    if sport_id:
        stmt = stmt.where(Story.sport_id == sport_id)
    if category:
        stmt = stmt.where(Story.category == category)
    if assignee_id:
        stmt = stmt.where(Story.assignee_id == assignee_id)
    if q:
        stmt = stmt.where(Story.title.ilike(f"%{q}%"))
    rows, nxt = paginate(db, stmt, Story, limit, cursor)
    return Page(items=[StoryOut.model_validate(s) for s in rows], next_cursor=nxt)


@router.post("/stories", response_model=StoryDetail, status_code=201)
def create_story(body: StoryIn, db: DB, user: Annotated[User, Depends(require(P.stories_write))]):
    items = [get_or_404(db, SourceItem, i, "Source item") for i in body.source_item_ids]
    story = Story(title=body.title, category=body.category, sport_id=body.sport_id or items[0].sport_id,
                  event_key=items[0].event_key, entities={"teams": sorted({t for i in items
                                                                           for t in i.entities.get("teams", [])})})
    db.add(story)
    db.flush()
    for i in items:
        db.add(StoryItem(story_id=story.id, item_id=i.id, added_by=user.id, method="manual"))
        i.status = ItemStatus.clustered
    audit(db, actor_id=user.id, action="story.created", entity_type="story", entity_id=story.id,
          summary={"items": [str(i.id) for i in items]})
    db.commit()
    return _detail(db, story)


@router.get("/stories/{story_id}", response_model=StoryDetail)
def get_story(story_id: uuid.UUID, db: DB, _: Annotated[User, Depends(require(P.stories_read))]):
    return _detail(db, get_or_404(db, Story, story_id, "Story"))


@router.patch("/stories/{story_id}", response_model=StoryDetail)
def patch_story(story_id: uuid.UUID, body: StoryPatch, db: DB,
                user: Annotated[User, Depends(require(P.stories_write))]):
    story = get_or_404(db, Story, story_id, "Story")
    if body.expected_version != story.version:
        raise version_conflict("Story")
    changes = body.model_dump(exclude_unset=True, exclude={"expected_version", "reason"})
    if "assignee_id" in changes and changes["assignee_id"] and not db.get(User, changes["assignee_id"]):
        raise NotFound("Assignee not found.")
    if "state" in changes and changes["state"] != story.state:
        check_transition(STORY_TRANSITIONS, "story", story.state, changes["state"])
    before = {k: getattr(story, k) for k in changes}
    for k, v in changes.items():
        setattr(story, k, v)
    story.version += 1
    audit(db, actor_id=user.id, action="story.updated", entity_type="story", entity_id=story.id,
          summary={"before": {k: str(v) for k, v in before.items()}, "after": {k: str(v) for k, v in changes.items()},
                   "reason": body.reason})
    db.commit()
    return _detail(db, story)


@router.post("/stories/roundup", response_model=StoryDetail, status_code=201)
def create_roundup(body: RoundupIn, db: DB, user: Annotated[User, Depends(require(P.stories_write))]):
    """A new story holding copies of several games' verified scores/fixtures, for one roundup post.

    The original stories are untouched, so each game can still get its own post.
    """
    story = editorial.build_roundup(db, list(dict.fromkeys(body.story_ids)), body.title, user.id)
    audit(db, actor_id=user.id, action="story.roundup_created", entity_type="story", entity_id=story.id,
          summary={"games": len(story.entities.get("roundup_of", [])), "title": story.title})
    db.commit()
    return _detail(db, story)


@router.post("/stories/{story_id}/merge", response_model=StoryDetail)
def merge_story(story_id: uuid.UUID, body: MergeIn, db: DB,
                user: Annotated[User, Depends(require(P.stories_write))]):
    src = get_or_404(db, Story, story_id, "Story")
    target = get_or_404(db, Story, body.target_story_id, "Target story")
    if src.id == target.id or target.state == StoryState.merged:
        raise Conflict("Choose a different, active target story.", code="INVALID_TARGET")
    check_transition(STORY_TRANSITIONS, "story", src.state, StoryState.merged)
    have = set(db.scalars(select(StoryItem.item_id).where(StoryItem.story_id == target.id)))
    moved = []
    for si in db.scalars(select(StoryItem).where(StoryItem.story_id == src.id)):
        if si.item_id not in have:
            db.add(StoryItem(story_id=target.id, item_id=si.item_id, added_by=user.id, method="merge"))
            moved.append(str(si.item_id))
    # history preserved: source story keeps its items/claims and points at the target
    src.state, src.merged_into_id = StoryState.merged, target.id
    src.version += 1
    target.version += 1
    if target.state in (StoryState.verified, StoryState.disputed):
        target.state = StoryState.researching
    job = create_job(db, "verify", entity_type="story", entity_id=target.id, requested_by=user.id)
    emit(db, "story.verify", {"job_id": job.id, "story_id": target.id, "actor_id": user.id})
    audit(db, actor_id=user.id, action="story.merged", entity_type="story", entity_id=src.id,
          summary={"into": str(target.id), "items_moved": moved, "reason": body.reason})
    db.commit()
    relay_after_commit()
    return _detail(db, target)


@router.post("/stories/{story_id}/split", response_model=StoryDetail, status_code=201)
def split_story(story_id: uuid.UUID, body: SplitIn, db: DB,
                user: Annotated[User, Depends(require(P.stories_write))]):
    src = get_or_404(db, Story, story_id, "Story")
    links = {si.item_id: si for si in db.scalars(select(StoryItem).where(StoryItem.story_id == src.id))}
    missing = [str(i) for i in body.item_ids if i not in links]
    if missing:
        raise ValidationFailed("Items are not part of this story.", details=[{"item_ids": missing}])
    if len(body.item_ids) >= len(links):
        raise ValidationFailed("Leave at least one item in the original story.")
    first = db.get(SourceItem, body.item_ids[0])
    new = Story(title=body.title or first.headline, category=category_for(first.item_type), sport_id=src.sport_id,
                league_id=src.league_id, event_key=first.event_key, entities=dict(first.entities or {}))
    db.add(new)
    db.flush()
    for iid in body.item_ids:
        db.delete(links[iid])
        db.add(StoryItem(story_id=new.id, item_id=iid, added_by=user.id, method="split"))
        # evidence from moved items no longer supports the original story's claims
        for ev in db.scalars(select(ClaimEvidence).join(Claim, Claim.id == ClaimEvidence.claim_id)
                             .where(Claim.story_id == src.id, ClaimEvidence.item_id == iid)):
            db.delete(ev)
    db.flush()
    src.version += 1
    for sid in (src.id, new.id):
        job = create_job(db, "verify", entity_type="story", entity_id=sid, requested_by=user.id)
        emit(db, "story.verify", {"job_id": job.id, "story_id": sid, "actor_id": user.id})
    audit(db, actor_id=user.id, action="story.split", entity_type="story", entity_id=src.id,
          summary={"new_story": str(new.id), "items": [str(i) for i in body.item_ids], "reason": body.reason})
    db.commit()
    relay_after_commit()
    return _detail(db, new)


@router.post("/stories/{story_id}/verify", response_model=JobAccepted, status_code=202)
def verify_story(story_id: uuid.UUID, db: DB, user: Annotated[User, Depends(require(P.stories_write))]):
    story = get_or_404(db, Story, story_id, "Story")
    if story.state in (StoryState.merged, StoryState.rejected):
        raise Conflict(f"Story is {story.state}.", code="INVALID_STATE")
    job = create_job(db, "verify", entity_type="story", entity_id=story.id, requested_by=user.id)
    emit(db, "story.verify", {"job_id": job.id, "story_id": story.id, "actor_id": user.id})
    db.commit()
    relay_after_commit()
    return JobAccepted(job_id=job.id)


@router.patch("/claims/{claim_id}", response_model=ClaimOut)
def decide_claim(claim_id: uuid.UUID, body: ClaimPatch, db: DB,
                 user: Annotated[User, Depends(require(P.claims_review))]):
    claim = get_or_404(db, Claim, claim_id, "Claim")
    if body.expected_version != claim.version:
        raise version_conflict("Claim")
    ev_ids = {e.id for e in claim.evidence}
    if body.status == ClaimStatus.verified:
        if not body.evidence_ids or not set(body.evidence_ids) <= ev_ids:
            raise ValidationFailed("Verifying a claim requires evidence ids attached to it.",
                                   code="EVIDENCE_REQUIRED")
        if any(e.contradicts for e in claim.evidence if e.id in set(body.evidence_ids)):
            raise ValidationFailed("Selected evidence contradicts the claim value.", code="EVIDENCE_CONTRADICTS")
    if body.status == ClaimStatus.rumor and body.label != "rumor":
        raise ValidationFailed("Running a rumour requires label 'rumor'.", code="RUMOR_LABEL_REQUIRED")
    before = {"status": claim.status, "label": claim.label, "value": claim.value_json}
    if body.value_json is not None:
        claim.value_json = body.value_json
    claim.status, claim.label = body.status, body.label
    claim.decided_by, claim.decision_reason = user.id, body.reason
    if body.status == ClaimStatus.verified:
        # reviewer resolved the conflict in favour of the selected evidence
        chosen = set(body.evidence_ids)
        claim.contradiction = False
        for e in claim.evidence:
            e.contradicts = e.id not in chosen and e.value_json != claim.value_json
    claim.version += 1
    story = db.get(Story, claim.story_id)
    db.flush()
    recompute_story_state(db, story, user.id)
    audit(db, actor_id=user.id, action="claim.decided", entity_type="claim", entity_id=claim.id,
          summary={"before": before, "after": {"status": claim.status, "label": claim.label}, "reason": body.reason,
                   "evidence_ids": [str(e) for e in body.evidence_ids]})
    db.commit()
    return claim


@router.post("/claims/{claim_id}/reverify", response_model=ClaimOut)
def reverify_claim(claim_id: uuid.UUID, db: DB, user: Annotated[User, Depends(require(P.claims_review))]):
    claim = get_or_404(db, Claim, claim_id, "Claim")
    claim.decided_by = None
    verify_claim(claim)
    claim.version += 1
    recompute_story_state(db, db.get(Story, claim.story_id), user.id)
    db.commit()
    return claim


@router.post("/stories/{story_id}/drafts", response_model=DraftCreated, status_code=202)
def create_draft(story_id: uuid.UUID, body: DraftIn, db: DB, user: Annotated[User, Depends(require(P.drafts_write))]):
    story = get_or_404(db, Story, story_id, "Story")
    draft = editorial.create_draft(db, story, category=body.category, language=body.language,
                                   platforms=list(dict.fromkeys(body.platforms)), template_id=body.template_id,
                                   author_id=user.id)
    job = create_job(db, "generate", entity_type="draft", entity_id=draft.id, requested_by=user.id)
    emit(db, "draft.generate", {"job_id": job.id, "draft_id": draft.id})
    audit(db, actor_id=user.id, action="draft.created", entity_type="draft", entity_id=draft.id,
          summary={"story_id": str(story.id), "platforms": draft.platforms})
    db.commit()
    relay_after_commit()
    return DraftCreated(draft_id=draft.id, job_id=job.id)


@router.post("/stories/{story_id}/corrections", response_model=CorrectionOut, status_code=201)
def open_correction(story_id: uuid.UUID, body: CorrectionIn, db: DB,
                    user: Annotated[User, Depends(require(P.corrections_write))]):
    get_or_404(db, Story, story_id, "Story")
    corr = publishing.open_correction(db, story_id=story_id, prior_job_ids=body.prior_job_ids,
                                      corrected_revision_id=body.corrected_revision_id, reason=body.reason,
                                      action=body.action, actor_id=user.id)
    db.commit()
    return corr
