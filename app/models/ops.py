from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.domain.states import AutomationMode, JobState
from app.models.base import Base, CreatedMixin, IdMixin, TimestampMixin, VersionMixin, utcnow


class BackgroundJob(IdMixin, TimestampMixin, Base):
    """Status record for anything returned as ``202 {job_id}``."""

    __tablename__ = "background_jobs"

    kind: Mapped[str] = mapped_column(String(64), index=True)
    state: Mapped[str] = mapped_column(String(16), default=JobState.queued, index=True)
    entity_type: Mapped[str | None] = mapped_column(String(32))
    entity_id: Mapped[uuid.UUID | None]
    result: Mapped[dict] = mapped_column(default=dict)
    safe_error: Mapped[str | None] = mapped_column(Text)
    trace_id: Mapped[str | None] = mapped_column(String(64))
    requested_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    started_at: Mapped[datetime | None]
    ended_at: Mapped[datetime | None]


class OutboxEvent(IdMixin, CreatedMixin, Base):
    """Transactional outbox: written in the same transaction as the state change it announces."""

    __tablename__ = "outbox"
    __table_args__ = (Index("ix_outbox_unsent", "sent_at", "created_at"),)

    topic: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict] = mapped_column(default=dict)
    sent_at: Mapped[datetime | None]
    retries: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text)
    available_at: Mapped[datetime] = mapped_column(default=utcnow)


class AuditEvent(IdMixin, CreatedMixin, Base):
    __tablename__ = "audit_events"
    __table_args__ = (
        Index("ix_audit_entity", "entity_type", "entity_id"),
        Index("ix_audit_created", "created_at"),
    )

    actor_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), index=True)
    actor_type: Mapped[str] = mapped_column(String(16), default="user")  # user|system
    action: Mapped[str] = mapped_column(String(64), index=True)
    entity_type: Mapped[str] = mapped_column(String(32))
    entity_id: Mapped[uuid.UUID | None]
    summary: Mapped[dict] = mapped_column(default=dict)  # safe before/after summary, no secrets
    correlation_id: Mapped[str | None] = mapped_column(String(64))


class AutomationRule(IdMixin, TimestampMixin, VersionMixin, Base):
    __tablename__ = "automation_rules"

    name: Mapped[str] = mapped_column(String(128))
    category: Mapped[str] = mapped_column(String(32))
    sport_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("sports.id"))
    allowed_source_ids: Mapped[list] = mapped_column(default=list)
    mode: Mapped[str] = mapped_column(String(16), default=AutomationMode.off)
    # {"min_verified_claims": 1, "min_source_tier": 2, "min_confidence": 0.9}
    thresholds: Mapped[dict] = mapped_column(default=dict)
    quotas: Mapped[dict] = mapped_column(default=dict)  # {"per_day": 10}
    platforms: Mapped[list] = mapped_column(default=list)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    effective_at: Mapped[datetime | None]
    history: Mapped[list] = mapped_column(default=list)  # previous versions, append-only


class SystemFlag(TimestampMixin, Base):
    __tablename__ = "system_flags"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[dict] = mapped_column(default=dict)


class BrandSettings(IdMixin, TimestampMixin, VersionMixin, Base):
    __tablename__ = "brand_settings"

    name: Mapped[str] = mapped_column(String(128), default="Sports Desk")
    handle: Mapped[str | None] = mapped_column(String(64))
    colors: Mapped[dict] = mapped_column(
        default=lambda: {"primary": "#0B1F3A", "accent": "#F2C200", "text": "#FFFFFF"}
    )
    font_family: Mapped[str] = mapped_column(String(64), default="Inter, Arial, sans-serif")
    logo_asset_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("assets.id"))
    default_hashtags: Mapped[dict] = mapped_column(default=dict)  # per platform
    attribution_format: Mapped[str] = mapped_column(Text, default="Source: {source}")
    rumor_label: Mapped[str] = mapped_column(String(32), default="RUMOUR")
    developing_label: Mapped[str] = mapped_column(String(32), default="DEVELOPING")


class SecretRecord(IdMixin, TimestampMixin, Base):
    """Encrypted secret store (Fernet). Rows are referenced by ``ref``; plaintext never stored."""

    __tablename__ = "secrets"

    ref: Mapped[str] = mapped_column(String(200), unique=True)
    ciphertext: Mapped[str] = mapped_column(Text)
    key_version: Mapped[int] = mapped_column(Integer, default=1)
    rotated_at: Mapped[datetime | None]
