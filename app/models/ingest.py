from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.domain.states import ItemStatus
from app.models.base import Base, CreatedMixin, IdMixin, TimestampMixin, VersionMixin, utcnow


class Source(IdMixin, TimestampMixin, VersionMixin, Base):
    __tablename__ = "sources"

    name: Mapped[str] = mapped_column(String(200))
    kind: Mapped[str] = mapped_column(String(32))  # rss | licensed_api | manual
    endpoint: Mapped[str | None] = mapped_column(Text)
    sport_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("sports.id"), index=True)
    # 1 = official/authoritative, 2 = licensed structured data, 3 = reputable media, 4 = other
    tier: Mapped[int] = mapped_column(Integer, default=3)
    poll_seconds: Mapped[int] = mapped_column(Integer, default=300)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # e.g. {"store_excerpt": true, "max_excerpt_chars": 280, "allow_model_input": true,
    #       "retention_days": 30, "commercial_use": false, "attribution": "Source: X"}
    rights_policy: Mapped[dict] = mapped_column(default=dict)
    allowed_hosts: Mapped[list] = mapped_column(default=list)
    secret_ref: Mapped[str | None] = mapped_column(String(200))  # never the secret itself
    cursor: Mapped[str | None] = mapped_column(Text)
    last_synced_at: Mapped[datetime | None]
    last_error: Mapped[str | None] = mapped_column(Text)


class SourceItem(IdMixin, TimestampMixin, Base):
    __tablename__ = "source_items"
    __table_args__ = (
        UniqueConstraint("source_id", "external_id"),
        UniqueConstraint("source_id", "content_hash"),
        Index("ix_source_items_fetched", "fetched_at"),
        Index("ix_source_items_published", "source_published_at"),
    )

    source_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("sources.id"), index=True)
    external_id: Mapped[str | None] = mapped_column(String(256))
    canonical_url: Mapped[str | None] = mapped_column(Text)
    content_hash: Mapped[str] = mapped_column(String(64))
    # Syndicated copies of the same report share a family key and count as ONE source.
    family_key: Mapped[str] = mapped_column(String(64), index=True)
    headline: Mapped[str] = mapped_column(Text)
    excerpt: Mapped[str | None] = mapped_column(Text)  # only if rights permit, truncated
    item_type: Mapped[str] = mapped_column(String(32), default="news")
    language: Mapped[str] = mapped_column(String(8), default="en")
    sport_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("sports.id"), index=True)
    league_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("leagues.id"))
    event_key: Mapped[str | None] = mapped_column(String(200), index=True)
    entities: Mapped[dict] = mapped_column(default=dict)  # {"teams": [uuid], "players": [uuid]}
    meta: Mapped[dict] = mapped_column("metadata", default=dict)  # permitted structured fields
    rights: Mapped[dict] = mapped_column(default=dict)
    status: Mapped[str] = mapped_column(String(16), default=ItemStatus.new, index=True)
    source_published_at: Mapped[datetime | None]
    fetched_at: Mapped[datetime] = mapped_column(default=utcnow)
    retention_until: Mapped[datetime | None] = mapped_column(index=True)
    submitted_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))


class IngestRun(IdMixin, CreatedMixin, Base):
    __tablename__ = "ingest_runs"

    source_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("sources.id"), index=True)
    job_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("background_jobs.id"))
    started_at: Mapped[datetime] = mapped_column(default=utcnow)
    ended_at: Mapped[datetime | None]
    state: Mapped[str] = mapped_column(String(16), default="running")
    items_new: Mapped[int] = mapped_column(Integer, default=0)
    items_duplicate: Mapped[int] = mapped_column(Integer, default=0)
    safe_error: Mapped[str | None] = mapped_column(Text)
    trace_id: Mapped[str | None] = mapped_column(String(64))
