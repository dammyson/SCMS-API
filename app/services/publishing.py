"""Publication pipeline (spec A07/A09).

Guarantees:
* Jobs are created only for an approved revision whose approval hash matches its content hash.
* The worker claims a job atomically (conditional UPDATE + lease) and re-checks pause, account
  health, approval hash, rights, policy and quotas immediately before sending.
* An attempt row is committed BEFORE the provider request; provider IDs are committed as soon
  as they are known.
* Any ambiguous outcome becomes UNKNOWN and is resolved by reconciliation, never by reposting.
"""

from __future__ import annotations

import os
import socket
import time
import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.core.audit import audit
from app.core.backoff import backoff_seconds
from app.core.errors import Conflict, NotFound, ValidationFailed, version_conflict
from app.core.flags import publishing_paused
from app.core.logging import get_logger
from app.core.redis import incr_window, peek_window, short_lock
from app.core.secrets import get_secret, put_secret
from app.core.security import content_hash
from app.db import SessionLocal
from app.domain.states import (
    DELIVERY_TRANSITIONS,
    UNSENT_DELIVERY_STATES,
    AccountStatus,
    AttemptOutcome,
    Decision,
    DeliveryState,
    RevisionState,
    StoryState,
    check_transition,
)
from app.models import (
    Approval,
    Asset,
    Correction,
    IdempotencyRecord,
    PublishAttempt,
    PublishJob,
    Revision,
    SocialAccount,
    Variant,
)
from app.models.base import utcnow
from app.providers.base import (
    ERROR_AUTH,
    ERROR_TRANSIENT,
    AccountCreds,
    MediaRef,
    ProviderError,
    PublishRequest,
)
from app.providers.meta import is_public_https
from app.providers.registry import get_auth_provider, get_provider
from app.services.editorial import compute_revision_hash
from app.services.policy import validate_revision
from app.storage import cloudinary
from app.storage.base import get_storage
from app.workers.registry import emit

log = get_logger(__name__)
WORKER_ID = f"{socket.gethostname()}:{os.getpid()}"
NON_RETRYABLE = {"APPROVAL_INVALID", "SUPERSEDED", "ACCOUNT_DISCONNECTED"}


def _transition(job: PublishJob, target: str) -> None:
    check_transition(DELIVERY_TRANSITIONS, "delivery", job.state, target)
    job.state = target
    job.version += 1


def valid_approval(db: Session, rev: Revision) -> Approval | None:
    a = db.scalar(select(Approval).where(Approval.revision_id == rev.id)
                  .order_by(Approval.reviewed_at.desc()).limit(1))
    if (a and a.decision == Decision.approve and rev.state == RevisionState.approved
            and a.approved_content_hash and a.approved_content_hash == rev.content_hash):
        return a
    return None


def job_view(job: PublishJob) -> dict[str, Any]:
    return {"id": str(job.id), "state": job.state, "platform": job.platform, "account_id": str(job.account_id),
            "scheduled_at": job.scheduled_at.isoformat(), "kind": job.kind}


# --- creation ------------------------------------------------------------------------------

def create_jobs(db: Session, *, user_id: uuid.UUID, revision_id: uuid.UUID, account_ids: list[uuid.UUID],
                scheduled_at: datetime | None, idempotency_key: str,
                correction_id: uuid.UUID | None = None) -> tuple[int, dict]:
    if not idempotency_key or len(idempotency_key) > 120:
        raise ValidationFailed("Idempotency-Key header is required (max 120 chars).", code="IDEMPOTENCY_KEY_REQUIRED")
    req_hash = content_hash({"revision_id": str(revision_id), "account_ids": sorted(str(a) for a in account_ids),
                             "scheduled_at": scheduled_at.isoformat() if scheduled_at else None,
                             "correction_id": str(correction_id) if correction_id else None})
    prior = db.scalar(select(IdempotencyRecord).where(IdempotencyRecord.scope == "publish_jobs",
                                                      IdempotencyRecord.key == idempotency_key))
    if prior:
        if prior.request_hash != req_hash:
            raise Conflict("Idempotency-Key was already used with a different request.", code="IDEMPOTENCY_KEY_REUSED")
        return prior.status_code, prior.response

    rev = db.get(Revision, revision_id)
    if not rev:
        raise NotFound("Revision not found.")
    approval = valid_approval(db, rev)
    if not approval:
        raise Conflict("Approve this exact revision before publishing.", code="REVISION_NOT_APPROVED")
    kind = "standard"
    if correction_id:
        corr = db.get(Correction, correction_id)
        if not corr or corr.corrected_revision_id != rev.id:
            raise Conflict("Correction does not reference this revision.", code="CORRECTION_MISMATCH")
        if approval.reviewed_at < corr.created_at:
            raise Conflict("Corrections need a fresh approval made after the correction was opened.",
                           code="REAPPROVAL_REQUIRED")
        kind = "correction"
    if not account_ids:
        raise ValidationFailed("Select at least one account.")
    variants = {v.platform: v for v in rev.variants}
    when = scheduled_at or utcnow()
    jobs: list[PublishJob] = []
    for aid in dict.fromkeys(account_ids):
        acct = db.get(SocialAccount, aid)
        if not acct or acct.env != settings.env:
            raise NotFound(f"Account {aid} not found in this environment.")
        if acct.status != AccountStatus.active:
            raise Conflict(f"Account {acct.display_name or aid} is {acct.status}.", code="ACCOUNT_NOT_ACTIVE")
        v = variants.get(acct.platform)
        if not v:
            raise ValidationFailed(f"Revision has no {acct.platform} variant.", code="NO_VARIANT_FOR_PLATFORM")
        if kind == "standard" and db.scalar(select(PublishJob.id).where(
                PublishJob.revision_id == rev.id, PublishJob.account_id == acct.id, PublishJob.kind == "standard",
                PublishJob.state != DeliveryState.cancelled)):
            raise Conflict(f"Revision is already scheduled for {acct.display_name or acct.id}.",
                           code="ALREADY_SCHEDULED")
        job = PublishJob(revision_id=rev.id, variant_id=v.id, account_id=acct.id, platform=acct.platform, kind=kind,
                         correction_id=correction_id, scheduled_at=when, next_attempt_at=when,
                         idempotency_key=f"{idempotency_key}:{acct.id}", approved_content_hash=rev.content_hash,
                         created_by=user_id)
        db.add(job)
        jobs.append(job)
    try:
        db.flush()
    except IntegrityError as e:
        raise Conflict("A delivery for this revision/account already exists.", code="ALREADY_SCHEDULED") from e
    response = {"jobs": [job_view(j) for j in jobs]}
    db.add(IdempotencyRecord(scope="publish_jobs", key=idempotency_key, request_hash=req_hash, response=response,
                             status_code=202, user_id=user_id))
    for j in jobs:
        audit(db, actor_id=user_id, action="publish_job.created", entity_type="publish_job", entity_id=j.id,
              summary={"revision_id": str(rev.id), "account_id": str(j.account_id), "scheduled_at": when.isoformat(),
                       "kind": kind, "approved_content_hash": rev.content_hash})
    if when <= utcnow() + timedelta(seconds=5):
        emit(db, "publish.dispatch", {})
    return 202, response


# --- dispatch & send ------------------------------------------------------------------------

def dispatch_due(db: Session, limit: int = 50) -> int:
    if publishing_paused(db):
        return 0
    due = list(db.scalars(
        select(PublishJob).where(PublishJob.state.in_([DeliveryState.scheduled, DeliveryState.retry_wait]),
                                 PublishJob.next_attempt_at <= utcnow())
        .order_by(PublishJob.next_attempt_at).limit(limit).with_for_update(skip_locked=True)))
    n = 0
    for job in due:
        acct = db.get(SocialAccount, job.account_id)
        if acct.status == AccountStatus.paused:
            continue
        _transition(job, DeliveryState.queued)
        emit(db, "publish.send", {"job_id": job.id})
        n += 1
    return n


def _claim(job_id: uuid.UUID) -> bool:
    with SessionLocal() as db:
        res = db.execute(
            update(PublishJob)
            .where(PublishJob.id == job_id, PublishJob.state == DeliveryState.queued)
            .values(state=DeliveryState.publishing, locked_by=WORKER_ID,
                    lease_until=utcnow() + timedelta(seconds=settings.publish_lease_seconds),
                    attempt_count=PublishJob.attempt_count + 1, version=PublishJob.version + 1,
                    updated_at=utcnow()))
        db.commit()
        return res.rowcount == 1


def _defer(db: Session, job: PublishJob, seconds: int, code: str, msg: str) -> None:
    """Return a claimed job to the schedule without having sent anything."""
    job.attempt_count = max(0, job.attempt_count - 1)
    _transition(job, DeliveryState.scheduled)
    job.next_attempt_at = utcnow() + timedelta(seconds=seconds)
    job.error_code, job.safe_error, job.lease_until, job.locked_by = code, msg, None, None


def _fail(db: Session, job: PublishJob, code: str, msg: str) -> None:
    _transition(job, DeliveryState.failed)
    job.error_code, job.safe_error, job.lease_until, job.locked_by = code, msg[:500], None, None
    audit(db, actor_id=None, action="publish_job.failed", entity_type="publish_job", entity_id=job.id,
          summary={"error_code": code})


def _creds(db: Session, acct: SocialAccount) -> AccountCreds:
    return AccountCreds(acct.external_account_id, get_secret(db, acct.token_secret_ref),
                        get_secret(db, acct.refresh_secret_ref))


def _needs_refresh(acct: SocialAccount, ahead: timedelta) -> bool:
    return bool(acct.expires_at and acct.expires_at <= utcnow() + ahead)


def ensure_fresh_token(db: Session, acct: SocialAccount, *, ahead_seconds: int | None = None,
                       rejected_token: str | None = None) -> bool:
    """Refresh the account's access token if it expires within ``ahead_seconds``.

    ``rejected_token``: the provider just refused this token (401), so refresh now, unless another
    worker already replaced it. Returns True when a refresh happened. The provider rotates refresh
    tokens, so both are stored under a lock and the old ones are never reused.
    """
    ahead = timedelta(seconds=settings.token_refresh_ahead_seconds if ahead_seconds is None else ahead_seconds)
    if rejected_token is None and not _needs_refresh(acct, ahead):
        return False
    adapter = get_auth_provider(db, acct.platform)
    if not adapter.supports_refresh or not acct.refresh_secret_ref:
        raise ProviderError(ERROR_AUTH, "TOKEN_EXPIRED", "token expired; reconnect the account")
    with short_lock(f"token-refresh:{acct.id}", 60) as got:
        if not got:
            raise ProviderError(ERROR_TRANSIENT, "TOKEN_REFRESH_IN_PROGRESS", "token refresh in progress")
        db.refresh(acct)
        if rejected_token is None:
            if not _needs_refresh(acct, ahead):
                return False
        elif get_secret(db, acct.token_secret_ref) != rejected_token:
            return False  # someone refreshed while we were sending
        new = adapter.refresh(_creds(db, acct))
        acct.token_secret_ref = put_secret(db, new.access_token, acct.token_secret_ref.removeprefix("db:")
                                           if acct.token_secret_ref else None)
        if new.refresh_token:
            acct.refresh_secret_ref = put_secret(db, new.refresh_token, acct.refresh_secret_ref.removeprefix("db:")
                                                 if acct.refresh_secret_ref else None)
        acct.expires_at = utcnow() + timedelta(seconds=new.expires_in) if new.expires_in else None
        acct.version += 1
        audit(db, actor_id=None, action="social_account.token_refreshed", entity_type="social_account",
              entity_id=acct.id, summary={"expires_at": acct.expires_at.isoformat() if acct.expires_at else None,
                                          "after_rejection": rejected_token is not None})
        db.commit()
        return True


def _refresh_after_401(job: PublishJob, account_id: uuid.UUID, creds: AccountCreds) -> bool:
    """Refresh once for a rejected token, in its own transaction so the attempt record is untouched.

    False: the token can't be renewed (reconnect the account) or the job is out of attempts.
    """
    if not creds.access_token or not creds.refresh_token or job.attempt_count >= settings.publish_max_attempts:
        return False
    with SessionLocal() as s:
        already = s.scalar(select(PublishAttempt.id).where(
            PublishAttempt.job_id == job.id, PublishAttempt.outcome == AttemptOutcome.auth_error).limit(1))
        if already:  # a fresh token was refused too: the grant itself is gone
            return False
        try:
            ensure_fresh_token(s, s.get(SocialAccount, account_id), rejected_token=creds.access_token)
        except ProviderError as e:
            log.warning("token_refresh_after_401_failed", extra={"account_id": str(account_id), "code": e.code})
            return False
    return True


def _automated_story_changed(db: Session, job: PublishJob, rev: Revision) -> bool:
    """A machine-approved post only goes out while its story is still verified."""
    from app.models import Draft, Story, User
    from app.services.automation import SYSTEM_EMAIL

    if not job.created_by or job.kind != "standard":
        return False
    creator = db.get(User, job.created_by)
    if not creator or creator.email != SYSTEM_EMAIL:
        return False
    draft = db.get(Draft, rev.draft_id)
    story = db.get(Story, draft.story_id) if draft else None
    return not story or story.state != StoryState.verified


def _preflight(db: Session, job: PublishJob) -> tuple[SocialAccount, Revision, Variant] | None:
    acct = db.get(SocialAccount, job.account_id)
    if publishing_paused(db):
        _defer(db, job, 60, "PUBLISHING_PAUSED", "Publishing is paused.")
        return None
    if acct.status == AccountStatus.paused:
        _defer(db, job, 300, "ACCOUNT_PAUSED", "Account is paused.")
        return None
    if acct.status != AccountStatus.active:
        _fail(db, job, "ACCOUNT_UNAVAILABLE", f"Account is {acct.status}.")
        return None
    rev = db.get(Revision, job.revision_id)
    if not valid_approval(db, rev) or rev.content_hash != job.approved_content_hash \
            or compute_revision_hash(db, rev) != job.approved_content_hash:
        _fail(db, job, "APPROVAL_INVALID", "Revision is no longer approved with the same content.")
        return None
    if _automated_story_changed(db, job, rev):
        _fail(db, job, "AUTOMATION_STORY_CHANGED",
              "Auto-post stopped: the story is no longer verified. Review it and retry if it still stands.")
        return None
    report = validate_revision(db, rev, for_publish=True)
    if not report.ok:
        codes = sorted({i.code for i in report.issues if i.severity == "block"})
        _fail(db, job, "POLICY_BLOCKED", "Blocked at send time: " + ", ".join(codes))
        return None
    if peek_window(f"posts:{acct.id}", 86400) >= settings.publish_daily_cap_per_account:
        _defer(db, job, 3600, "QUOTA_EXCEEDED", "Daily post cap reached for this account.")
        return None
    variant = db.get(Variant, job.variant_id)
    adapter = get_provider(db, acct.platform)
    problems = adapter.validate(variant.caption, [None] * len(variant.media_asset_ids or []))  # type: ignore[list-item]
    if problems:
        _fail(db, job, "FORMAT_INVALID", "; ".join(problems))
        return None
    return acct, rev, variant


def _jpeg_copy(key: str, mime: str) -> tuple[str, str]:
    """Instagram's publishing API accepts JPEG only: store (once) and use a JPEG copy of other images."""
    if mime == "image/jpeg":
        return key, mime
    storage = get_storage()
    jpg_key = f"{key}.jpg"
    if not storage.get(jpg_key):
        import io

        from PIL import Image

        src = storage.get(key) or b""
        with Image.open(io.BytesIO(src)) as im:
            flat = Image.new("RGB", im.size, (255, 255, 255))
            rgba = im.convert("RGBA")
            flat.paste(rgba, mask=rgba.split()[-1])
            buf = io.BytesIO()
            flat.save(buf, format="JPEG", quality=92, optimize=True)
        storage.put(jpg_key, buf.getvalue(), "image/jpeg")
    return jpg_key, "image/jpeg"


def _media(db: Session, variant: Variant, platform: str | None = None) -> list[MediaRef]:
    storage = get_storage()
    refs = []
    for aid in variant.media_asset_ids or []:
        a = db.get(Asset, uuid.UUID(str(aid)))
        key, mime = _jpeg_copy(a.object_key, a.mime) if platform == "instagram" else (a.object_key, a.mime)
        url = storage.signed_get_url(key, ttl=max(3600, settings.signed_url_ttl_seconds))
        if platform == "instagram" and not is_public_https(url) and cloudinary.configured():
            # Instagram downloads the image itself: give it a public HTTPS copy.
            url = cloudinary.upload(key, storage.get(key) or b"", mime)
        refs.append(MediaRef(url=url, mime=mime, alt_text=variant.alt_text,
                             load_bytes=lambda k=key: get_storage().get(k) or b""))
    return refs


def send_job(job_id: uuid.UUID) -> dict[str, Any]:
    if not _claim(job_id):
        return {"skipped": "not claimable"}
    # 1. preflight + persist attempt BEFORE the external request
    with SessionLocal() as db:
        job = db.get(PublishJob, job_id)
        ok = _preflight(db, job)
        if ok is None:
            db.commit()
            return {"state": job.state, "error_code": job.error_code}
        acct, rev, variant = ok
        try:
            ensure_fresh_token(db, acct)
        except ProviderError as e:
            if e.kind == ERROR_TRANSIENT:
                _defer(db, job, 30, e.code, e.message)
            else:
                acct.status, acct.last_error = AccountStatus.auth_error, e.code
                _fail(db, job, e.code, e.message)
            db.commit()
            return {"state": job.state, "error_code": job.error_code}
        try:
            media = _media(db, variant, acct.platform)
        except ProviderError as e:  # the image host failed; nothing was sent to the platform
            if e.kind == ERROR_TRANSIENT and job.attempt_count < settings.publish_max_attempts:
                _defer(db, job, 120, e.code, e.message)
            else:
                _fail(db, job, e.code, e.message)
            db.commit()
            return {"state": job.state, "error_code": job.error_code}
        reply_to = None
        if job.kind == "correction":
            corr = db.get(Correction, job.correction_id)
            if corr.action == "reply":
                prior = db.scalar(select(PublishJob).where(PublishJob.id.in_([uuid.UUID(x) for x in corr.old_job_ids]),
                                                           PublishJob.account_id == acct.id,
                                                           PublishJob.remote_post_id.isnot(None)))
                reply_to = prior.remote_post_id if prior else None
        fingerprint = content_hash({"caption": variant.caption, "media": [m.url.split("?")[0] for m in media],
                                    "account": acct.external_account_id, "reply_to": reply_to})
        attempt = PublishAttempt(id=uuid.uuid4(), job_id=job.id, attempt_no=job.attempt_count,
                                  request_fingerprint=fingerprint)
        db.add(attempt)
        creds = _creds(db, acct)
        req = PublishRequest(caption=variant.caption, media=media, idempotency_key=job.idempotency_key,
                             reply_to_remote_id=reply_to)
        platform, attempt_id = acct.platform, attempt.id
        db.commit()
        adapter = get_provider(db, platform)

    def on_progress(**ids):
        with SessionLocal() as s:
            a = s.get(PublishAttempt, attempt_id)
            if ids.get("container_id"):
                a.remote_container_id = ids["container_id"]
            if ids.get("media_ids"):
                a.remote_media_ids = list(ids["media_ids"])
            if ids.get("provider_request_id"):
                a.provider_request_id = ids["provider_request_id"]
            s.commit()

    # 2. external request
    started = time.monotonic()
    result, error, unexpected = None, None, False
    try:
        result = adapter.publish(creds, req, on_progress)
    except ProviderError as e:
        error = e
    except Exception:  # noqa: BLE001 - outcome unknowable: the request may have been sent
        log.exception("publish_unexpected_error", extra={"job_id": str(job_id)})
        unexpected = True
    duration = int((time.monotonic() - started) * 1000)

    # 3. record the outcome
    with SessionLocal() as db:
        job = db.get(PublishJob, job_id)
        attempt = db.get(PublishAttempt, attempt_id)
        acct = db.get(SocialAccount, job.account_id)
        attempt.ended_at, attempt.duration_ms = utcnow(), duration
        job.lease_until, job.locked_by = None, None
        if result:
            attempt.outcome = AttemptOutcome.success
            attempt.provider_request_id = result.provider_request_id or attempt.provider_request_id
            attempt.remote_container_id = result.container_id or attempt.remote_container_id
            attempt.remote_media_ids = result.media_ids or attempt.remote_media_ids
            _mark_published(db, job, result.remote_post_id, result.remote_url, actor_id=None, how="provider")
            incr_window(f"posts:{acct.id}", 86400)
        elif unexpected or (error and error.kind == "unknown"):
            attempt.outcome = AttemptOutcome.unknown
            attempt.safe_error = error.message if error else "unexpected worker error during send"
            _transition(job, DeliveryState.unknown)
            job.error_code = error.code if error else "WORKER_ERROR"
            job.safe_error = "Outcome unknown. Reconcile before any retry."
            log.error("ALERT delivery_unknown", extra={
                "job_id": str(job.id), "account_id": str(acct.id), "alert": True,
                "provider_request_id": attempt.provider_request_id})
            audit(db, actor_id=None, action="publish_job.unknown", entity_type="publish_job", entity_id=job.id,
                  summary={"error_code": job.error_code})
        else:
            assert error is not None
            attempt.http_status, attempt.safe_error = error.http_status, error.message[:500]
            attempt.provider_request_id = error.provider_request_id or attempt.provider_request_id
            if error.kind == ERROR_TRANSIENT:
                attempt.outcome = AttemptOutcome.transient_error
                if job.attempt_count >= settings.publish_max_attempts:
                    _fail(db, job, error.code, f"Gave up after {job.attempt_count} attempts: {error.message}")
                else:
                    _transition(job, DeliveryState.retry_wait)
                    delay = backoff_seconds(job.attempt_count, settings.publish_backoff_base_seconds,
                                            settings.publish_backoff_cap_seconds, error.retry_after)
                    job.next_attempt_at = utcnow() + timedelta(seconds=delay)
                    job.error_code, job.safe_error = error.code, error.message[:500]
            elif error.kind == ERROR_AUTH and error.code == "UNAUTHORIZED" \
                    and _refresh_after_401(job, acct.id, creds):
                # The token was refused before anything was created: retry once with the new token.
                attempt.outcome = AttemptOutcome.auth_error
                _transition(job, DeliveryState.retry_wait)
                job.next_attempt_at = utcnow() + timedelta(seconds=5)
                job.error_code, job.safe_error = "TOKEN_REFRESHED", "Token was refreshed; retrying."
            elif error.kind == ERROR_AUTH:
                attempt.outcome = AttemptOutcome.auth_error
                acct.status, acct.last_error = AccountStatus.auth_error, error.code
                audit(db, actor_id=None, action="social_account.auth_error", entity_type="social_account",
                      entity_id=acct.id, summary={"error_code": error.code})
                _fail(db, job, error.code, "Account authorization failed; reconnect the account.")
            else:
                attempt.outcome = AttemptOutcome.permanent_error
                _fail(db, job, error.code, error.message)
        db.commit()
        return {"state": job.state, "error_code": job.error_code, "remote_post_id": job.remote_post_id}


def _mark_published(db: Session, job: PublishJob, remote_id: str, url: str | None, *, actor_id, how: str) -> None:
    _transition(job, DeliveryState.published)
    job.remote_post_id, job.remote_url, job.published_at = remote_id, url, utcnow()
    job.error_code = job.safe_error = None
    audit(db, actor_id=actor_id, action="publish_job.published", entity_type="publish_job", entity_id=job.id,
          summary={"remote_post_id": remote_id, "via": how})
    if job.kind == "correction" and job.correction_id:
        corr = db.get(Correction, job.correction_id)
        corr.remote_ids = [*(corr.remote_ids or []), remote_id]
        corr.state, corr.outcome = "published", f"correction posted via {job.platform}"
    if publishing_paused(db):
        log.warning("late_success_during_pause", extra={"job_id": str(job.id)})


def expire_leases(db: Session) -> int:
    """A job stuck in 'publishing' past its lease crashed mid-send: mark UNKNOWN, never resend."""
    n = 0
    stuck = select(PublishJob).where(PublishJob.state == DeliveryState.publishing,
                                     PublishJob.lease_until < utcnow()).with_for_update(skip_locked=True)
    for job in db.scalars(stuck):
        _transition(job, DeliveryState.unknown)
        job.error_code, job.safe_error = "LEASE_EXPIRED", "Worker stopped mid-send. Reconcile before any retry."
        att = db.scalar(select(PublishAttempt).where(PublishAttempt.job_id == job.id,
                                                     PublishAttempt.outcome == AttemptOutcome.pending))
        if att:
            att.outcome, att.ended_at = AttemptOutcome.unknown, utcnow()
        log.error("ALERT delivery_unknown", extra={"job_id": str(job.id), "alert": True, "reason": "lease_expired"})
        n += 1
    return n


def recover_unsent(db: Session) -> dict:
    """Deliveries left in 'queued' because their send task never ran (e.g. the worker lost its
    database connection). Nothing was sent: a send always moves the job to 'publishing' first.

    Recent ones go back to the schedule and are retried; ones already too late are parked in the
    queue (scheduled, no send time) for a person to reschedule or cancel, never posted late."""
    now = utcnow()
    stuck = db.scalars(select(PublishJob).where(
        PublishJob.state == DeliveryState.queued,
        PublishJob.updated_at < now - timedelta(minutes=settings.publish_stuck_queued_minutes))
        .with_for_update(skip_locked=True)).all()
    retried = parked = 0
    for job in stuck:
        _transition(job, DeliveryState.scheduled)
        due = job.scheduled_at if job.scheduled_at.tzinfo else job.scheduled_at.replace(tzinfo=now.tzinfo)
        if due >= now - timedelta(minutes=settings.publish_late_window_minutes):
            job.next_attempt_at = now
            job.error_code, job.safe_error = None, None
            retried += 1
            action = "publish_job.requeued"
        else:
            job.next_attempt_at = None  # not sent automatically any more
            job.error_code = "SEND_NOT_STARTED"
            job.safe_error = (f"Was due {due:%d %b %H:%M} UTC but the worker never started sending it. "
                              "Nothing was posted. Reschedule or cancel it.")
            parked += 1
            action = "publish_job.parked"
            log.error("ALERT delivery_not_started", extra={"job_id": str(job.id), "alert": True})
        audit(db, actor_id=None, action=action, entity_type="publish_job", entity_id=job.id,
              summary={"platform": job.platform, "scheduled_at": due.isoformat()})
    if retried:
        emit(db, "publish.dispatch", {})
    return {"requeued": retried, "parked": parked}


# --- operator actions ------------------------------------------------------------------------

def cancel(db: Session, job: PublishJob, actor_id: uuid.UUID, reason: str | None) -> PublishJob:
    if job.state not in UNSENT_DELIVERY_STATES:
        raise Conflict(f"Only unsent deliveries can be cancelled (is {job.state}).", code="INVALID_STATE")
    _transition(job, DeliveryState.cancelled)
    job.error_code = "CANCELLED"
    audit(db, actor_id=actor_id, action="publish_job.cancelled", entity_type="publish_job", entity_id=job.id,
          summary={"reason": reason})
    return job


def retry(db: Session, job: PublishJob, actor_id: uuid.UUID) -> PublishJob:
    if job.state == DeliveryState.unknown:
        raise Conflict("Outcome is unknown: reconcile first. Unknown deliveries are never retried blindly.",
                       code="RECONCILE_REQUIRED")
    if job.state != DeliveryState.failed:
        raise Conflict(f"Only failed deliveries can be retried (is {job.state}).", code="INVALID_STATE")
    if job.error_code in NON_RETRYABLE:
        raise Conflict("This failure needs a new approved revision, not a retry.", code="NOT_RETRYABLE")
    acct = db.get(SocialAccount, job.account_id)
    if acct.status != AccountStatus.active:
        raise Conflict(f"Account is {acct.status}; reconnect or resume it first.", code="ACCOUNT_NOT_ACTIVE")
    _transition(job, DeliveryState.queued)
    job.next_attempt_at, job.error_code, job.safe_error = utcnow(), None, None
    emit(db, "publish.send", {"job_id": job.id})
    audit(db, actor_id=actor_id, action="publish_job.retried", entity_type="publish_job", entity_id=job.id)
    return job


def reschedule(db: Session, job: PublishJob, scheduled_at: datetime, expected_version: int,
               actor_id: uuid.UUID) -> PublishJob:
    if job.version != expected_version:
        raise version_conflict("Delivery")
    if job.state != DeliveryState.scheduled:
        raise Conflict("Schedule can only change before the delivery is claimed.", code="INVALID_STATE")
    before = job.scheduled_at
    job.scheduled_at = job.next_attempt_at = scheduled_at
    job.version += 1
    audit(db, actor_id=actor_id, action="publish_job.rescheduled", entity_type="publish_job", entity_id=job.id,
          summary={"from": before.isoformat(), "to": scheduled_at.isoformat()})
    if scheduled_at <= utcnow():
        emit(db, "publish.dispatch", {})
    return job


def reconcile(db: Session, job: PublishJob, actor_id: uuid.UUID, *, outcome: str | None = None,
              remote_post_id: str | None = None, remote_url: str | None = None, note: str | None = None) -> dict:
    if job.state not in (DeliveryState.unknown,):
        raise Conflict(f"Only unknown deliveries need reconciliation (is {job.state}).", code="INVALID_STATE")
    acct = db.get(SocialAccount, job.account_id)
    variant = db.get(Variant, job.variant_id)
    attempt = db.scalar(select(PublishAttempt).where(PublishAttempt.job_id == job.id)
                        .order_by(PublishAttempt.attempt_no.desc()).limit(1))
    since = (attempt.started_at if attempt else job.created_at) - timedelta(minutes=2)
    evidence = None
    if outcome is None:
        try:
            res = get_provider(db, acct.platform).reconcile(
                _creds(db, acct), caption=variant.caption, since=since,
                container_id=attempt.remote_container_id if attempt else None)
        except ProviderError as e:
            return {"resolved": False, "state": job.state, "evidence": f"provider check failed: {e.code}"}
        evidence = res.evidence
        if res.found is True:
            _mark_published(db, job, res.remote_post_id, res.remote_url, actor_id=actor_id, how="reconcile")
            if attempt:
                attempt.outcome = AttemptOutcome.success
        elif res.found is False:
            _transition(job, DeliveryState.failed)
            job.error_code, job.safe_error = "NOT_FOUND_ON_PROVIDER", "Reconciled: provider has no such post."
        else:
            return {"resolved": False, "state": job.state,
                    "evidence": evidence or "provider cannot confirm; an operator must record the outcome"}
    else:
        # authorised operator records the outcome they verified on the platform
        if outcome == "published":
            if not remote_post_id:
                raise ValidationFailed("remote_post_id is required to record a published outcome.")
            _mark_published(db, job, remote_post_id, remote_url, actor_id=actor_id, how="operator")
        elif outcome == "failed":
            _transition(job, DeliveryState.failed)
            job.error_code, job.safe_error = "OPERATOR_CONFIRMED_ABSENT", note or "Operator confirmed no post exists."
        else:
            raise ValidationFailed("outcome must be 'published' or 'failed'.")
        evidence = f"operator: {note or ''}".strip()
    audit(db, actor_id=actor_id, action="publish_job.reconciled", entity_type="publish_job", entity_id=job.id,
          summary={"state": job.state, "evidence": evidence})
    return {"resolved": True, "state": job.state, "remote_post_id": job.remote_post_id, "evidence": evidence}


def cancel_unsent_for_account(db: Session, account_id: uuid.UUID, actor_id: uuid.UUID, reason: str) -> int:
    n = 0
    for job in db.scalars(select(PublishJob).where(PublishJob.account_id == account_id,
                                                   PublishJob.state.in_(list(UNSENT_DELIVERY_STATES)))):
        _transition(job, DeliveryState.cancelled)
        job.error_code = "ACCOUNT_DISCONNECTED"
        audit(db, actor_id=actor_id, action="publish_job.cancelled", entity_type="publish_job", entity_id=job.id,
              summary={"reason": reason})
        n += 1
    return n


# --- corrections --------------------------------------------------------------------------

def open_correction(db: Session, *, story_id: uuid.UUID, prior_job_ids: list[uuid.UUID],
                    corrected_revision_id: uuid.UUID, reason: str, action: str, actor_id: uuid.UUID) -> Correction:
    from app.services.editorial import submit_revision

    rev = db.get(Revision, corrected_revision_id)
    if not rev or rev.draft.story_id != story_id:
        raise NotFound("Corrected revision not found in this story.")
    jobs = [db.get(PublishJob, j) for j in prior_job_ids]
    if not jobs or any(j is None for j in jobs):
        raise NotFound("Prior delivery not found.")
    for j in jobs:
        prior_rev = db.get(Revision, j.revision_id)
        if prior_rev.draft.story_id != story_id:
            raise ValidationFailed("Prior delivery belongs to another story.")
        if j.state != DeliveryState.published:
            raise Conflict("Only published deliveries can be corrected.", code="INVALID_STATE")
    if not reason.strip():
        raise ValidationFailed("A correction reason is required.", code="REASON_REQUIRED")
    if rev.state not in (RevisionState.draft, RevisionState.in_review):
        raise Conflict("Use a new revision for the correction; it must be (re)approved before sending.",
                       code="REAPPROVAL_REQUIRED")
    if rev.state == RevisionState.draft:
        submit_revision(db, rev, actor_id)
    corr = Correction(story_id=story_id, old_revision_id=jobs[0].revision_id,
                      old_job_ids=[str(j.id) for j in jobs], corrected_revision_id=rev.id, reason=reason,
                      action=action, actor_id=actor_id)
    db.add(corr)
    db.flush()
    audit(db, actor_id=actor_id, action="correction.opened", entity_type="correction", entity_id=corr.id,
          summary={"reason": reason, "prior_jobs": corr.old_job_ids, "corrected_revision": str(rev.id)})
    return corr
