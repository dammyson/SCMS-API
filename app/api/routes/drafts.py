from __future__ import annotations

import base64
import binascii
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy import select

from app.ai.llm import LLMError
from app.api.deps import DB, CurrentUser, get_or_404, require
from app.core.errors import Conflict, Forbidden, Unavailable, ValidationFailed, version_conflict
from app.core.pagination import paginate
from app.core.rbac import P
from app.domain.states import RevisionState
from app.models import Approval, BackgroundJob, Draft, Revision, Story, User
from app.schemas import (
    ApprovalOut,
    BackgroundJobOut,
    DecisionIn,
    DraftOut,
    DraftSummary,
    JobAccepted,
    Page,
    RegenerateIn,
    RenderIn,
    ReviewItem,
    RevisionIn,
    RevisionOut,
    StudioCardIn,
    StudioCardOut,
)
from app.services import editorial
from app.services.rendering import enqueue_render, save_studio_card
from app.workers.registry import relay_after_commit

router = APIRouter(tags=["drafts"])


@router.get("/drafts", response_model=Page[DraftSummary])
def list_drafts(db: DB, _: Annotated[User, Depends(require(P.stories_read))], limit: int | None = None,
                cursor: str | None = None, story_id: uuid.UUID | None = None):
    """Newest drafts first, each with its latest revision (for "continue where you left off")."""
    q = select(Draft)
    if story_id:
        q = q.where(Draft.story_id == story_id)
    rows, nxt = paginate(db, q, Draft, limit, cursor)
    items = []
    for d in rows:
        latest = d.revisions[-1] if d.revisions else None
        items.append(DraftSummary(id=d.id, story_id=d.story_id, category=d.category, platforms=d.platforms,
                                  author_id=d.author_id, version=d.version, created_at=d.created_at,
                                  updated_at=d.updated_at,
                                  latest_revision=RevisionOut.model_validate(latest) if latest else None))
    return Page(items=items, next_cursor=nxt)


@router.get("/drafts/{draft_id}", response_model=DraftOut)
def get_draft(draft_id: uuid.UUID, db: DB, _: Annotated[User, Depends(require(P.stories_read))]):
    return get_or_404(db, Draft, draft_id, "Draft")


@router.post("/drafts/{draft_id}/revisions", response_model=RevisionOut, status_code=201)
def save_revision(draft_id: uuid.UUID, body: RevisionIn, db: DB,
                  user: Annotated[User, Depends(require(P.drafts_write))]):
    draft = get_or_404(db, Draft, draft_id, "Draft")
    rev = editorial.save_revision(db, draft, body.model_dump(), user.id)
    db.commit()
    return rev


@router.post("/drafts/{draft_id}/regenerate", response_model=RevisionOut, status_code=201)
def regenerate(draft_id: uuid.UUID, body: RegenerateIn, db: DB,
               user: Annotated[User, Depends(require(P.drafts_write))]):
    """New AI wording for the headline or one platform caption; saved as a new revision."""
    draft = get_or_404(db, Draft, draft_id, "Draft")
    if body.expected_version is not None and body.expected_version != draft.version:
        raise version_conflict("Draft")
    try:
        rev = editorial.regenerate_field(db, draft, body.field, user.id)
    except LLMError as e:
        msg = {"LLM_NOT_CONFIGURED": "The AI writer isn't set up (check LLM_PROVIDER and its API key).",
               "LLM_RATE_LIMITED": "The AI writer is busy. Try again in a minute.",
               "LLM_REFUSED": "The AI writer declined. Edit the text directly instead."}.get(
            e.code, "The AI writer didn't respond properly. Try again, or edit the text directly.")
        raise Unavailable(msg, code=e.code) from e
    db.commit()
    return rev


@router.get("/revisions/{revision_id}", response_model=RevisionOut)
def get_revision(revision_id: uuid.UUID, db: DB, _: Annotated[User, Depends(require(P.stories_read))]):
    return get_or_404(db, Revision, revision_id, "Revision")


@router.post("/revisions/{revision_id}/render", response_model=JobAccepted, status_code=202)
def render_revision(revision_id: uuid.UUID, body: RenderIn, db: DB,
                    user: Annotated[User, Depends(require(P.drafts_write))]):
    rev = get_or_404(db, Revision, revision_id, "Revision")
    if rev.state in (RevisionState.superseded, RevisionState.rejected):
        raise Conflict(f"Revision is {rev.state}.", code="INVALID_STATE")
    job = enqueue_render(db, rev, body.template_version_id, body.fields, body.asset_ids, body.ratios, user.id)
    db.commit()
    relay_after_commit()
    return JobAccepted(job_id=job.id)


@router.post("/revisions/{revision_id}/card", response_model=StudioCardOut)
def save_card(revision_id: uuid.UUID, body: StudioCardIn, db: DB,
              user: Annotated[User, Depends(require(P.drafts_write))]):
    """Use the card designed in Studio as the post image (one PNG per platform ratio)."""
    rev = get_or_404(db, Revision, revision_id, "Revision")
    images: dict[str, bytes] = {}
    for ratio, data in body.images.items():
        raw = data.split(",", 1)[1] if data.startswith("data:") else data
        try:
            images[ratio] = base64.b64decode(raw, validate=True)
        except (binascii.Error, ValueError) as e:
            raise ValidationFailed(f"The {ratio} card is not valid base64.", code="CARD_INVALID") from e
    out = save_studio_card(db, rev, body.template_version_id, body.fields, body.asset_ids, images, user.id)
    db.commit()
    return out


@router.post("/revisions/{revision_id}/submit", response_model=RevisionOut)
def submit(revision_id: uuid.UUID, db: DB, user: Annotated[User, Depends(require(P.revisions_submit))]):
    rev = get_or_404(db, Revision, revision_id, "Revision")
    editorial.submit_revision(db, rev, user.id)
    db.commit()
    return rev


@router.get("/approvals", response_model=Page[ReviewItem])
def review_queue(db: DB, _: Annotated[User, Depends(require(P.approvals_read))], limit: int | None = None,
                 cursor: str | None = None, state: str = RevisionState.in_review):
    rows, nxt = paginate(db, select(Revision).where(Revision.state == state), Revision, limit, cursor)
    items = []
    for rev in rows:
        story = db.get(Story, rev.draft.story_id)
        approvals = db.scalars(select(Approval).where(Approval.revision_id == rev.id)
                               .order_by(Approval.reviewed_at)).all()
        items.append(ReviewItem(revision=RevisionOut.model_validate(rev), story_id=story.id, story_title=story.title,
                                approvals=[ApprovalOut.model_validate(a) for a in approvals]))
    return Page(items=items, next_cursor=nxt)


@router.post("/revisions/{revision_id}/decision", response_model=ApprovalOut)
def decide(revision_id: uuid.UUID, body: DecisionIn, db: DB,
           user: Annotated[User, Depends(require(P.approvals_decide))]):
    rev = get_or_404(db, Revision, revision_id, "Revision")
    approval = editorial.decide(db, rev, approver_id=user.id, decision=body.decision, reason=body.reason,
                                expected_content_hash=body.expected_content_hash)
    db.commit()
    return approval


@router.get("/jobs/{job_id}", response_model=BackgroundJobOut)
def get_job(job_id: uuid.UUID, db: DB, user: CurrentUser):
    job = get_or_404(db, BackgroundJob, job_id, "Job")
    if job.requested_by and job.requested_by != user.id and P.dashboard_read not in user.permissions:
        raise Forbidden("Not your job.")
    return job
