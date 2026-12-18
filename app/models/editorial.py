from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.domain.states import ClaimStatus, RevisionState, StoryState
from app.models.base import Base, CreatedMixin, IdMixin, TimestampMixin, VersionMixin


class Story(IdMixin, TimestampMixin, VersionMixin, Base):
    __tablename__ = "stories"
    __table_args__ = (
        Index("ix_stories_state_priority", "state", "priority"),
        Index("ix_stories_event_time", "event_key", "created_at"),
    )

    title: Mapped[str] = mapped_column(Text)
    category: Mapped[str] = mapped_column(String(32), default="news")
    sport_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("sports.id"), index=True)
    league_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("leagues.id"))
    event_key: Mapped[str | None] = mapped_column(String(200))
    state: Mapped[str] = mapped_column(String(16), default=StoryState.new)
    priority: Mapped[int] = mapped_column(Integer, default=0)
    assignee_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    entities: Mapped[dict] = mapped_column(default=dict)
    is_developing: Mapped[bool] = mapped_column(Boolean, default=False)
    merged_into_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("stories.id"))
    last_item_at: Mapped[datetime | None]


class StoryItem(IdMixin, CreatedMixin, Base):
    __tablename__ = "story_items"
    __table_args__ = (UniqueConstraint("story_id", "item_id"),)

    story_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("stories.id", ondelete="CASCADE"), index=True)
    item_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("source_items.id"), index=True)
    added_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    method: Mapped[str] = mapped_column(String(16), default="auto")  # auto|manual|merge|split


class Claim(IdMixin, TimestampMixin, VersionMixin, Base):
    __tablename__ = "claims"
    __table_args__ = (UniqueConstraint("story_id", "fact_key"),)

    story_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("stories.id", ondelete="CASCADE"), index=True)
    fact_key: Mapped[str] = mapped_column(String(128))  # e.g. "result.score", "transfer.fee"
    claim_type: Mapped[str] = mapped_column(String(32), default="fact")  # score|quote|transfer|injury|fact
    value_json: Mapped[dict] = mapped_column(default=dict)
    status: Mapped[str] = mapped_column(String(16), default=ClaimStatus.pending)
    confidence: Mapped[float] = mapped_column(Float, default=0.0)  # advisory only
    valid_at: Mapped[datetime | None]
    contradiction: Mapped[bool] = mapped_column(Boolean, default=False)
    is_opinion: Mapped[bool] = mapped_column(Boolean, default=False)
    label: Mapped[str | None] = mapped_column(String(32))  # e.g. "rumor", "developing"
    decided_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    decision_reason: Mapped[str | None] = mapped_column(Text)

    evidence: Mapped[list[ClaimEvidence]] = relationship(lazy="selectin", cascade="all, delete-orphan")


class ClaimEvidence(IdMixin, CreatedMixin, Base):
    __tablename__ = "claim_evidence"
    __table_args__ = (UniqueConstraint("claim_id", "item_id"),)

    claim_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("claims.id", ondelete="CASCADE"), index=True)
    item_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("source_items.id"), index=True)
    excerpt_locator: Mapped[dict] = mapped_column(default=dict)  # {"field": "metadata.home_score"} or char span
    independence_group: Mapped[str] = mapped_column(String(64))  # source family key
    value_json: Mapped[dict] = mapped_column(default=dict)
    contradicts: Mapped[bool] = mapped_column(Boolean, default=False)
    source_tier: Mapped[int] = mapped_column(Integer, default=3)


class Draft(IdMixin, TimestampMixin, VersionMixin, Base):
    __tablename__ = "drafts"

    story_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("stories.id"), index=True)
    category: Mapped[str] = mapped_column(String(32))
    language: Mapped[str] = mapped_column(String(8), default="en")
    platforms: Mapped[list] = mapped_column(default=list)
    template_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("templates.id"))
    author_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    # set when an automation rule created the draft; drives auto-submit / auto-approve / schedule
    automation_rule_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("automation_rules.id"))
    latest_revision_no: Mapped[int] = mapped_column(Integer, default=0)

    revisions: Mapped[list[Revision]] = relationship(
        lazy="selectin", order_by="Revision.number", back_populates="draft"
    )


class Revision(IdMixin, CreatedMixin, Base):
    """A draft version. Once submitted it is immutable and identified by its content hash."""

    __tablename__ = "revisions"
    __table_args__ = (UniqueConstraint("draft_id", "number"),)

    draft_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("drafts.id"), index=True)
    number: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(24), default=RevisionState.draft, index=True)
    headline: Mapped[str] = mapped_column(Text)
    body: Mapped[str | None] = mapped_column(Text)
    labels: Mapped[list] = mapped_column(default=list)  # "rumor", "developing", "opinion"
    claim_refs: Mapped[list] = mapped_column(default=list)  # [{"claim_id", "evidence_ids": []}]
    generated: Mapped[bool] = mapped_column(Boolean, default=False)
    model: Mapped[str | None] = mapped_column(String(64))
    prompt_version: Mapped[str | None] = mapped_column(String(64))
    ai_run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("ai_runs.id"))
    validation: Mapped[dict] = mapped_column(default=dict)  # {"ok": bool, "issues": [...]}
    content_hash: Mapped[str | None] = mapped_column(String(64))
    author_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    submitted_at: Mapped[datetime | None]
    superseded_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("revisions.id"))

    draft: Mapped[Draft] = relationship(back_populates="revisions", lazy="joined")
    variants: Mapped[list[Variant]] = relationship(lazy="selectin", cascade="all, delete-orphan")


class Variant(IdMixin, TimestampMixin, Base):
    __tablename__ = "variants"
    __table_args__ = (UniqueConstraint("revision_id", "platform"),)

    revision_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("revisions.id", ondelete="CASCADE"), index=True)
    platform: Mapped[str] = mapped_column(String(16))
    caption: Mapped[str] = mapped_column(Text)
    media_asset_ids: Mapped[list] = mapped_column(default=list)
    alt_text: Mapped[str | None] = mapped_column(Text)
    attribution: Mapped[str | None] = mapped_column(Text)
    template_version_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("template_versions.id"))
    format_validation: Mapped[dict] = mapped_column(default=dict)


class AIRun(IdMixin, CreatedMixin, Base):
    __tablename__ = "ai_runs"

    story_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("stories.id"), index=True)
    job_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("background_jobs.id"))
    purpose: Mapped[str] = mapped_column(String(32))  # extract|generate
    provider: Mapped[str] = mapped_column(String(32))
    model: Mapped[str] = mapped_column(String(64))
    prompt_version: Mapped[str] = mapped_column(String(64))
    input_evidence_ids: Mapped[list] = mapped_column(default=list)
    output_revision_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("revisions.id", use_alter=True))
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    estimated_cost: Mapped[float] = mapped_column(Float, default=0.0)
    checks: Mapped[dict] = mapped_column(default=dict)
    state: Mapped[str] = mapped_column(String(16), default="running")
    started_at: Mapped[datetime | None]
    ended_at: Mapped[datetime | None]
    safe_error: Mapped[str | None] = mapped_column(Text)
    trace_id: Mapped[str | None] = mapped_column(String(64))
