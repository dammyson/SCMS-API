"""Sports catalog: leagues, teams and players with the aliases ingestion uses to recognise them."""

from __future__ import annotations

import re
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.api.deps import DB, get_or_404, require
from app.core.audit import audit
from app.core.errors import Conflict, ValidationFailed
from app.core.rbac import P
from app.models import League, Player, Sport, Team, User
from app.schemas import (
    LeagueIn,
    LeagueOut,
    LeaguePatch,
    PlayerIn,
    PlayerOut,
    PlayerPatch,
    TeamIn,
    TeamOut,
    TeamPatch,
)

router = APIRouter(tags=["sports catalog"])


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:64] or "league"


def _commit(db, what: str, *, flush_only: bool = False) -> None:
    try:
        db.flush() if flush_only else db.commit()
    except IntegrityError as e:
        db.rollback()
        raise Conflict(f"{what} with that name already exists.", code="DUPLICATE") from e


def _check_league(db, league_id: uuid.UUID | None, sport_id: uuid.UUID) -> None:
    if league_id is None:
        return
    league = db.get(League, league_id)
    if not league or league.sport_id != sport_id:
        raise ValidationFailed("That league doesn't belong to this sport.", code="LEAGUE_INVALID")


def _check_team(db, team_id: uuid.UUID | None, sport_id: uuid.UUID) -> None:
    if team_id is None:
        return
    team = db.get(Team, team_id)
    if not team or team.sport_id != sport_id:
        raise ValidationFailed("That team doesn't belong to this sport.", code="TEAM_INVALID")


# --- leagues ---------------------------------------------------------------------------------------

@router.post("/leagues", response_model=LeagueOut, status_code=201)
def create_league(body: LeagueIn, db: DB, user: Annotated[User, Depends(require(P.catalog_write))]):
    get_or_404(db, Sport, body.sport_id, "Sport")
    league = League(sport_id=body.sport_id, name=body.name.strip(), slug=_slug(body.name), aliases=body.aliases)
    db.add(league)
    _commit(db, "A league", flush_only=True)
    audit(db, actor_id=user.id, action="league.created", entity_type="league", entity_id=league.id,
          summary={"name": league.name})
    _commit(db, "A league")
    return league


@router.patch("/leagues/{league_id}", response_model=LeagueOut)
def patch_league(league_id: uuid.UUID, body: LeaguePatch, db: DB,
                 user: Annotated[User, Depends(require(P.catalog_write))]):
    league = get_or_404(db, League, league_id, "League")
    changes = body.model_dump(exclude_unset=True)
    if "name" in changes:
        changes["name"] = changes["name"].strip()
    for k, v in changes.items():
        setattr(league, k, v)
    audit(db, actor_id=user.id, action="league.updated", entity_type="league", entity_id=league.id,
          summary={"changed": sorted(changes)})
    _commit(db, "A league")
    return league


# --- teams -----------------------------------------------------------------------------------------

@router.get("/teams", response_model=list[TeamOut])
def list_teams(db: DB, _: Annotated[User, Depends(require(P.dashboard_read))],
               sport_id: uuid.UUID | None = None, league_id: uuid.UUID | None = None):
    q = select(Team).order_by(Team.name)
    if sport_id:
        q = q.where(Team.sport_id == sport_id)
    if league_id:
        q = q.where(Team.league_id == league_id)
    return db.scalars(q).all()


@router.post("/teams", response_model=TeamOut, status_code=201)
def create_team(body: TeamIn, db: DB, user: Annotated[User, Depends(require(P.catalog_write))]):
    get_or_404(db, Sport, body.sport_id, "Sport")
    _check_league(db, body.league_id, body.sport_id)
    team = Team(sport_id=body.sport_id, league_id=body.league_id, name=body.name.strip(),
                short_name=(body.short_name or "").strip() or None, aliases=body.aliases)
    db.add(team)
    _commit(db, "A team in this league", flush_only=True)
    audit(db, actor_id=user.id, action="team.created", entity_type="team", entity_id=team.id,
          summary={"name": team.name})
    _commit(db, "A team in this league")
    return team


@router.patch("/teams/{team_id}", response_model=TeamOut)
def patch_team(team_id: uuid.UUID, body: TeamPatch, db: DB,
               user: Annotated[User, Depends(require(P.catalog_write))]):
    team = get_or_404(db, Team, team_id, "Team")
    changes = body.model_dump(exclude_unset=True)
    if "league_id" in changes:
        _check_league(db, changes["league_id"], team.sport_id)
    if "name" in changes:
        changes["name"] = changes["name"].strip()
    if "short_name" in changes:
        changes["short_name"] = (changes["short_name"] or "").strip() or None
    for k, v in changes.items():
        setattr(team, k, v)
    audit(db, actor_id=user.id, action="team.updated", entity_type="team", entity_id=team.id,
          summary={"changed": sorted(changes)})
    _commit(db, "A team in this league")
    return team


# --- players ---------------------------------------------------------------------------------------

@router.get("/players", response_model=list[PlayerOut])
def list_players(db: DB, _: Annotated[User, Depends(require(P.dashboard_read))],
                 sport_id: uuid.UUID | None = None, team_id: uuid.UUID | None = None):
    q = select(Player).order_by(Player.name)
    if sport_id:
        q = q.where(Player.sport_id == sport_id)
    if team_id:
        q = q.where(Player.team_id == team_id)
    return db.scalars(q).all()


@router.post("/players", response_model=PlayerOut, status_code=201)
def create_player(body: PlayerIn, db: DB, user: Annotated[User, Depends(require(P.catalog_write))]):
    get_or_404(db, Sport, body.sport_id, "Sport")
    _check_team(db, body.team_id, body.sport_id)
    player = Player(sport_id=body.sport_id, team_id=body.team_id, name=body.name.strip(), aliases=body.aliases)
    db.add(player)
    _commit(db, "A player", flush_only=True)
    audit(db, actor_id=user.id, action="player.created", entity_type="player", entity_id=player.id,
          summary={"name": player.name})
    _commit(db, "A player")
    return player


@router.patch("/players/{player_id}", response_model=PlayerOut)
def patch_player(player_id: uuid.UUID, body: PlayerPatch, db: DB,
                 user: Annotated[User, Depends(require(P.catalog_write))]):
    player = get_or_404(db, Player, player_id, "Player")
    changes = body.model_dump(exclude_unset=True)
    if "team_id" in changes:
        _check_team(db, changes["team_id"], player.sport_id)
    if "name" in changes:
        changes["name"] = changes["name"].strip()
    for k, v in changes.items():
        setattr(player, k, v)
    audit(db, actor_id=user.id, action="player.updated", entity_type="player", entity_id=player.id,
          summary={"changed": sorted(changes)})
    _commit(db, "A player")
    return player
