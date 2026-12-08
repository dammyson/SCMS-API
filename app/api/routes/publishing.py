from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query
from fastapi.responses import JSONResponse
from sqlalchemy import select

from app.api.deps import DB, get_or_404, require
from app.core.audit import audit
from app.core.flags import PUBLISHING_PAUSED, get_flag, set_flag
from app.core.pagination import paginate
from app.core.rbac import P
from app.models import PublishAttempt, PublishJob, User
from app.models.base import utcnow
from app.schemas import (
    AttemptOut,
    Page,
    PublishJobDetail,
    PublishJobOut,
    PublishJobPatch,
    PublishJobsIn,
    ReasonIn,
    ReconcileIn,
    RequiredReasonIn,
)
from app.services import publishing
from app.workers.registry import emit, relay_after_commit

router = APIRouter(tags=["publishing"])


def _detail(db, job: PublishJob) -> PublishJobDetail:
    attempts = db.scalars(select(PublishAttempt).where(PublishAttempt.job_id == job.id)
                          .order_by(PublishAttempt.attempt_no)).all()
    return PublishJobDetail(**PublishJobOut.model_validate(job).model_dump(),
                            attempts=[AttemptOut.model_validate(a) for a in attempts])


@router.post("/publish-jobs", status_code=202)
def create_publish_jobs(body: PublishJobsIn, db: DB, user: Annotated[User, Depends(require(P.publish_write))],
                        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None):
    status, response = publishing.create_jobs(
        db, user_id=user.id, revision_id=body.revision_id, account_ids=body.account_ids,
        scheduled_at=body.scheduled_at, idempotency_key=idempotency_key or "", correction_id=body.correction_id)
    db.commit()
    relay_after_commit()
    return JSONResponse(status_code=status, content=response)


@router.get("/publish-jobs", response_model=Page[PublishJobOut])
def list_jobs(db: DB, _: Annotated[User, Depends(require(P.publish_read))], limit: int | None = None,
              cursor: str | None = None, status: str | None = None, account_id: uuid.UUID | None = None,
              revision_id: uuid.UUID | None = None, from_: Annotated[datetime | None, Query(alias="from")] = None,
              to: datetime | None = None):
    q = select(PublishJob)
    if status:
        q = q.where(PublishJob.state == status)
    if account_id:
        q = q.where(PublishJob.account_id == account_id)
    if revision_id:
        q = q.where(PublishJob.revision_id == revision_id)
    if from_:
        q = q.where(PublishJob.scheduled_at >= from_)
    if to:
        q = q.where(PublishJob.scheduled_at < to)
    rows, nxt = paginate(db, q, PublishJob, limit, cursor)
    return Page(items=[PublishJobOut.model_validate(r) for r in rows], next_cursor=nxt)


@router.get("/publish-jobs/{job_id}", response_model=PublishJobDetail)
def get_job(job_id: uuid.UUID, db: DB, _: Annotated[User, Depends(require(P.publish_read))]):
    return _detail(db, get_or_404(db, PublishJob, job_id, "Delivery"))


@router.patch("/publish-jobs/{job_id}", response_model=PublishJobDetail)
def reschedule(job_id: uuid.UUID, body: PublishJobPatch, db: DB,
               user: Annotated[User, Depends(require(P.publish_write))]):
    job = get_or_404(db, PublishJob, job_id, "Delivery")
    publishing.reschedule(db, job, body.scheduled_at, body.expected_version, user.id)
    db.commit()
    relay_after_commit()
    return _detail(db, job)


@router.post("/publish-jobs/{job_id}/cancel", response_model=PublishJobDetail)
def cancel(job_id: uuid.UUID, body: ReasonIn, db: DB, user: Annotated[User, Depends(require(P.publish_write))]):
    job = get_or_404(db, PublishJob, job_id, "Delivery")
    publishing.cancel(db, job, user.id, body.reason)
    db.commit()
    return _detail(db, job)


@router.post("/publish-jobs/{job_id}/retry", response_model=PublishJobDetail)
def retry(job_id: uuid.UUID, db: DB, user: Annotated[User, Depends(require(P.publish_write))]):
    job = get_or_404(db, PublishJob, job_id, "Delivery")
    publishing.retry(db, job, user.id)
    db.commit()
    relay_after_commit()
    db.refresh(job)
    return _detail(db, job)


@router.post("/publish-jobs/{job_id}/reconcile")
def reconcile(job_id: uuid.UUID, body: ReconcileIn, db: DB,
              user: Annotated[User, Depends(require(P.publish_reconcile))]):
    job = get_or_404(db, PublishJob, job_id, "Delivery")
    result = publishing.reconcile(db, job, user.id, outcome=body.outcome, remote_post_id=body.remote_post_id,
                                  remote_url=body.remote_url, note=body.note)
    db.commit()
    return {**result, "job": _detail(db, job).model_dump(mode="json")}


@router.post("/publishing/pause")
def pause(body: RequiredReasonIn, db: DB, user: Annotated[User, Depends(require(P.publishing_pause))]):
    state = {"paused": True, "reason": body.reason, "by": str(user.id), "at": utcnow().isoformat()}
    set_flag(db, PUBLISHING_PAUSED, state)
    audit(db, actor_id=user.id, action="publishing.paused", entity_type="system", entity_id=None,
          summary={"reason": body.reason})
    db.commit()
    return {**state, "note": "New outbound requests stop now; requests already in flight may still finish."}


@router.post("/publishing/resume")
def resume(body: RequiredReasonIn, db: DB, user: Annotated[User, Depends(require(P.publishing_pause))]):
    before = get_flag(db, PUBLISHING_PAUSED)
    set_flag(db, PUBLISHING_PAUSED, {"paused": False, "reason": body.reason, "by": str(user.id),
                                     "at": utcnow().isoformat()})
    audit(db, actor_id=user.id, action="publishing.resumed", entity_type="system", entity_id=None,
          summary={"reason": body.reason, "paused_since": before.get("at")})
    emit(db, "publish.dispatch", {})
    db.commit()
    relay_after_commit()
    return {"paused": False}
