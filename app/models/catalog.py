"""Sports, leagues, teams, players and per-provider canonical entity mappings."""

from __future__ import annotations

import uuid

from sqlalchemy import ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, IdMixin, TimestampMixin


class Sport(IdMixin, TimestampMixin, Base):
    __tablename__ = "sports"

    slug: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(128))


class League(IdMixin, TimestampMixin, Base):
    __tablename__ = "leagues"
    __table_args__ = (UniqueConstraint("sport_id", "slug"),)

    sport_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("sports.id"), index=True)
    slug: Mapped[str] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(128))
    aliases: Mapped[list] = mapped_column(default=list)


class Team(IdMixin, TimestampMixin, Base):
    __tablename__ = "teams"
    __table_args__ = (UniqueConstraint("league_id", "name"),)

    sport_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("sports.id"), index=True)
    league_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("leagues.id"), index=True)
    name: Mapped[str] = mapped_column(String(128))
    short_name: Mapped[str | None] = mapped_column(String(32))
    aliases: Mapped[list] = mapped_column(default=list)


class Player(IdMixin, TimestampMixin, Base):
    __tablename__ = "players"

    sport_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("sports.id"), index=True)
    team_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("teams.id"), index=True)
    name: Mapped[str] = mapped_column(String(128), index=True)
    aliases: Mapped[list] = mapped_column(default=list)


class ExternalId(IdMixin, TimestampMixin, Base):
    """Provider ID → canonical entity. Provider IDs are matched before any fuzzy alias match."""

    __tablename__ = "external_ids"
    __table_args__ = (UniqueConstraint("provider", "entity_type", "external_id"),)

    provider: Mapped[str] = mapped_column(String(64))
    entity_type: Mapped[str] = mapped_column(String(16))  # sport|league|team|player|event
    external_id: Mapped[str] = mapped_column(String(128))
    entity_id: Mapped[uuid.UUID] = mapped_column(index=True)
