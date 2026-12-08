from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import BigInteger, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.domain.states import AssetClearance, AssetStatus
from app.models.base import Base, CreatedMixin, IdMixin, TimestampMixin, VersionMixin


class Asset(IdMixin, TimestampMixin, VersionMixin, Base):
    __tablename__ = "assets"

    kind: Mapped[str] = mapped_column(String(16), default="upload")  # upload|render|logo
    object_key: Mapped[str] = mapped_column(String(512), unique=True)
    hash: Mapped[str | None] = mapped_column(String(64), index=True)
    mime: Mapped[str] = mapped_column(String(64))
    size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    width: Mapped[int | None] = mapped_column(Integer)
    height: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16), default=AssetStatus.pending_upload)
    clearance: Mapped[str] = mapped_column(String(16), default=AssetClearance.pending, index=True)
    # {"license": "owned|licensed|cc-by", "commercial": true, "platforms": ["x", ...], "holder": "..."}
    rights_scope: Mapped[dict] = mapped_column(default=dict)
    expires_at: Mapped[datetime | None] = mapped_column(index=True)
    alt_text: Mapped[str | None] = mapped_column(Text)
    credit: Mapped[str | None] = mapped_column(Text)
    provenance: Mapped[dict] = mapped_column(default=dict)
    uploaded_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))


class Template(IdMixin, TimestampMixin, Base):
    __tablename__ = "templates"

    slug: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(128))
    category: Mapped[str] = mapped_column(String(32))  # match_result|news|transfer|preview|comparison
    latest_version: Mapped[int] = mapped_column(Integer, default=0)

    versions: Mapped[list[TemplateVersion]] = relationship(lazy="selectin", order_by="TemplateVersion.version")


class TemplateVersion(IdMixin, CreatedMixin, Base):
    __tablename__ = "template_versions"
    __table_args__ = (UniqueConstraint("template_id", "version"),)

    template_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("templates.id"), index=True)
    version: Mapped[int] = mapped_column(Integer)
    # {"fields": {"home": {"type": "string", "required": true, "max_length": 40}, ...}}
    field_schema: Mapped[dict] = mapped_column(default=dict)
    # {"html": "<jinja2 template>", "ratios": {"1:1": [1080,1080]}, "layout": {...pillow layout}}
    render_config: Mapped[dict] = mapped_column(default=dict)
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
