from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from app.domain.states import AccountStatus, AttemptOutcome, DeliveryState
from app.models.base import Base, CreatedMixin, IdMixin, TimestampMixin, VersionMixin, utcnow


class SocialAccount(IdMixin, TimestampMixin, VersionMixin, Base):
    __tablename__ = "social_accounts"
    __table_args__ = (UniqueConstraint("platform", "external_account_id", "env"),)

    platform: Mapped[str] = mapped_column(String(16))
    external_account_id: Mapped[str] = mapped_column(String(128))
    display_name: Mapped[str] = mapped_column(String(200), default="")
    env: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16), default=AccountStatus.active, index=True)
    token_secret_ref: Mapped[str | None] = mapped_column(String(200))
    refresh_secret_ref: Mapped[str | None] = mapped_column(String(200))
    granted_scopes: Mapped[list] = mapped_column(default=list)
    expires_at: Mapped[datetime | None]
    last_health_check_at: Mapped[datetime | None]
    last_error: Mapped[str | None] = mapped_column(Text)
    # Public profile as the provider shows it: name, username, avatar_url, verified.
    profile: Mapped[dict] = mapped_column(default=dict)
    connected_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))

    @property
    def auto_refresh(self) -> bool:
        """True when the server holds a refresh token and renews the access token on its own."""
        return bool(self.refresh_secret_ref)


class OAuthSession(IdMixin, CreatedMixin, Base):
    """Server-side half of an OAuth flow: PKCE verifier (encrypted ref) bound to a user/env."""

    __tablename__ = "oauth_sessions"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    platform: Mapped[str] = mapped_column(String(16))
    env: Mapped[str] = mapped_column(String(16))
    redirect_uri: Mapped[str] = mapped_column(Text)
    verifier_secret_ref: Mapped[str | None] = mapped_column(String(200))
    expires_at: Mapped[datetime]
    used_at: Mapped[datetime | None]


class Approval(IdMixin, CreatedMixin, Base):
    """Immutable reviewer decision bound to the exact revision content hash."""

    __tablename__ = "approvals"

    revision_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("revisions.id"), index=True)
    approver_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    decision: Mapped[str] = mapped_column(String(24))
    reason: Mapped[str | None] = mapped_column(Text)
    reviewed_at: Mapped[datetime] = mapped_column(default=utcnow)
    approved_content_hash: Mapped[str | None] = mapped_column(String(64))


class PublishJob(IdMixin, TimestampMixin, VersionMixin, Base):
    __tablename__ = "publish_jobs"
    __table_args__ = (
        Index("ix_publish_jobs_state_next", "state", "next_attempt_at"),
        # one standard delivery per revision/account; corrections are exempt
        Index(
            "uq_publish_jobs_standard_revision_account",
            "revision_id",
            "account_id",
            unique=True,
            postgresql_where=text("kind = 'standard' AND state <> 'cancelled'"),
            sqlite_where=text("kind = 'standard' AND state <> 'cancelled'"),
        ),
    )

    revision_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("revisions.id"), index=True)
    variant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("variants.id"))
    account_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("social_accounts.id"), index=True)
    platform: Mapped[str] = mapped_column(String(16))
    kind: Mapped[str] = mapped_column(String(16), default="standard")  # standard|correction
    correction_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("corrections.id"))
    scheduled_at: Mapped[datetime] = mapped_column(default=utcnow)
    state: Mapped[str] = mapped_column(String(16), default=DeliveryState.scheduled)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime | None]
    lease_until: Mapped[datetime | None]
    locked_by: Mapped[str | None] = mapped_column(String(128))
    remote_post_id: Mapped[str | None] = mapped_column(String(128))
    remote_url: Mapped[str | None] = mapped_column(Text)
    error_code: Mapped[str | None] = mapped_column(String(64))
    safe_error: Mapped[str | None] = mapped_column(Text)
    idempotency_key: Mapped[str] = mapped_column(String(200), unique=True)
    approved_content_hash: Mapped[str] = mapped_column(String(64))
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    published_at: Mapped[datetime | None]


class PublishAttempt(IdMixin, CreatedMixin, Base):
    __tablename__ = "publish_attempts"
    __table_args__ = (UniqueConstraint("job_id", "attempt_no"),)

    job_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("publish_jobs.id"), index=True)
    attempt_no: Mapped[int] = mapped_column(Integer)
    request_fingerprint: Mapped[str] = mapped_column(String(64))
    provider_request_id: Mapped[str | None] = mapped_column(String(128))
    remote_container_id: Mapped[str | None] = mapped_column(String(128))
    remote_media_ids: Mapped[list] = mapped_column(default=list)
    started_at: Mapped[datetime] = mapped_column(default=utcnow)
    ended_at: Mapped[datetime | None]
    outcome: Mapped[str] = mapped_column(String(24), default=AttemptOutcome.pending)
    http_status: Mapped[int | None] = mapped_column(Integer)
    safe_error: Mapped[str | None] = mapped_column(Text)
    duration_ms: Mapped[int | None] = mapped_column(Integer)


class IdempotencyRecord(IdMixin, CreatedMixin, Base):
    __tablename__ = "idempotency_records"
    __table_args__ = (UniqueConstraint("scope", "key"),)

    scope: Mapped[str] = mapped_column(String(64))
    key: Mapped[str] = mapped_column(String(200))
    request_hash: Mapped[str] = mapped_column(String(64))
    response: Mapped[dict] = mapped_column(default=dict)
    status_code: Mapped[int] = mapped_column(Integer, default=202)
    user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))


class Correction(IdMixin, TimestampMixin, Base):
    __tablename__ = "corrections"

    story_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("stories.id"), index=True)
    old_revision_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("revisions.id"))
    old_job_ids: Mapped[list] = mapped_column(default=list)
    corrected_revision_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("revisions.id"))
    reason: Mapped[str] = mapped_column(Text)
    action: Mapped[str] = mapped_column(String(16), default="new_post")  # new_post|reply
    state: Mapped[str] = mapped_column(String(24), default="pending_approval")
    outcome: Mapped[str | None] = mapped_column(Text)
    remote_ids: Mapped[list] = mapped_column(default=list)
    actor_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))


class MetricsSnapshot(IdMixin, CreatedMixin, Base):
    __tablename__ = "metrics_snapshots"
    __table_args__ = (UniqueConstraint("job_id", "measured_at", "metric_name"),)

    job_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("publish_jobs.id"), index=True)
    measured_at: Mapped[datetime]
    metric_name: Mapped[str] = mapped_column(String(64))
    value: Mapped[float | None] = mapped_column(Float)
    source: Mapped[str] = mapped_column(String(32))
    availability: Mapped[str] = mapped_column(String(16), default="available")  # available|unavailable
