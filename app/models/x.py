"""X discovery: monitored accounts, the posts found on them, and every X API call made (usage/cost).

Each monitored account is backed by a normal :class:`Source` (kind ``x``), so discovered posts enter
the usual pipeline (source items → stories → verification → drafts → approval) with that source's
tier and rights policy. These tables keep what is specific to X.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, Float, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, CreatedMixin, IdMixin, TimestampMixin, VersionMixin, utcnow


class XAccount(IdMixin, TimestampMixin, VersionMixin, Base):
    __tablename__ = "x_accounts"

    username: Mapped[str] = mapped_column(String(15))  # as entered/confirmed by X, without "@"
    username_key: Mapped[str] = mapped_column(String(15), unique=True)  # lower-case, for uniqueness
    x_user_id: Mapped[str | None] = mapped_column(String(32), unique=True)
    display_name: Mapped[str | None] = mapped_column(String(100))
    verified_type: Mapped[str | None] = mapped_column(String(16))  # blue | business | government | none
    protected: Mapped[bool] = mapped_column(Boolean, default=False)
    # pending | verified | not_found | suspended | protected | error
    status: Mapped[str] = mapped_column(String(16), default="pending")
    verified_at: Mapped[datetime | None]
    verification_error: Mapped[str | None] = mapped_column(Text)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    source_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("sources.id"), index=True)
    # Newest post collected: the next collection asks X only for posts after it.
    since_id: Mapped[str | None] = mapped_column(String(32))
    last_polled_at: Mapped[datetime | None]
    last_error: Mapped[str | None] = mapped_column(Text)
    notes: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))


class XPost(IdMixin, CreatedMixin, Base):
    """One discovered post. ``created_at`` is the discovery time."""

    __tablename__ = "x_posts"
    __table_args__ = (Index("ix_x_posts_published", "published_at"),)

    post_id: Mapped[str] = mapped_column(String(32), unique=True)
    account_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("x_accounts.id", ondelete="SET NULL"),
                                                         index=True)
    source_item_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("source_items.id"), index=True)
    author_id: Mapped[str] = mapped_column(String(32))
    author_name: Mapped[str | None] = mapped_column(String(100))
    author_username: Mapped[str] = mapped_column(String(15), index=True)
    text: Mapped[str | None] = mapped_column(Text)  # cleared when retention ends
    url: Mapped[str] = mapped_column(Text)
    lang: Mapped[str | None] = mapped_column(String(8))
    # References only ({media_key, type, url, preview_image_url, width, height, duration_ms}):
    # media is never downloaded, stored or reused.
    media: Mapped[list] = mapped_column(default=list)
    has_media: Mapped[bool] = mapped_column(Boolean, default=False)
    # {like_count, repost_count, reply_count, quote_count, bookmark_count, impression_count} at discovery
    metrics: Mapped[dict] = mapped_column(default=dict)
    like_count: Mapped[int] = mapped_column(Integer, default=0)  # copied out for filtering
    published_at: Mapped[datetime | None]
    discovered_at: Mapped[datetime] = mapped_column(default=utcnow)
    retention_until: Mapped[datetime | None] = mapped_column(index=True)
    purged: Mapped[bool] = mapped_column(Boolean, default=False)


class XApiCall(IdMixin, CreatedMixin, Base):
    """One request to the X API, for rate limits, spending limits, usage reports and error history."""

    __tablename__ = "x_api_calls"
    __table_args__ = (Index("ix_x_api_calls_created", "created_at"),)

    endpoint: Mapped[str] = mapped_column(String(64))  # tweets/search/recent | users/by
    trigger: Mapped[str] = mapped_column(String(16))  # schedule | manual | verify
    account_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("x_accounts.id", ondelete="SET NULL"))
    requested_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    status_code: Mapped[int | None] = mapped_column(Integer)
    ok: Mapped[bool] = mapped_column(Boolean, default=False)
    posts_read: Mapped[int] = mapped_column(Integer, default=0)
    users_read: Mapped[int] = mapped_column(Integer, default=0)
    estimated_cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    rate_limit_remaining: Mapped[int | None] = mapped_column(Integer)
    rate_limit_reset_at: Mapped[datetime | None]
    error: Mapped[str | None] = mapped_column(Text)
    trace_id: Mapped[str | None] = mapped_column(String(64))
