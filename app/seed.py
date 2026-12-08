"""Idempotent reference data: roles, default templates, brand settings and a starter sports catalog."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.rbac import ROLE_DESCRIPTIONS, ROLE_PERMISSIONS
from app.models import League, Role, Sport, Team, Template, TemplateVersion
from app.render.defaults import DEFAULT_TEMPLATES
from app.services.editorial import get_brand

SPORTS = [("football", "Football"), ("basketball", "Basketball"), ("tennis", "Tennis"), ("cricket", "Cricket")]


def seed_reference(db: Session) -> None:
    for name, perms in ROLE_PERMISSIONS.items():
        role = db.scalar(select(Role).where(Role.name == name))
        if not role:
            db.add(Role(name=name, description=ROLE_DESCRIPTIONS[name], permissions=sorted(perms)))
        else:  # keep built-in roles in sync with code
            role.permissions, role.description = sorted(perms), ROLE_DESCRIPTIONS[name]
    for slug, name in SPORTS:
        if not db.scalar(select(Sport).where(Sport.slug == slug)):
            db.add(Sport(slug=slug, name=name))
    for t in DEFAULT_TEMPLATES:
        if not db.scalar(select(Template).where(Template.slug == t["slug"])):
            tmpl = Template(slug=t["slug"], name=t["name"], category=t["category"], latest_version=1)
            db.add(tmpl)
            db.flush()
            db.add(TemplateVersion(template_id=tmpl.id, version=1, field_schema=t["field_schema"],
                                   render_config=t["render_config"]))
    get_brand(db)
    db.flush()


def seed_demo_catalog(db: Session) -> None:
    """Fictional league/teams matching the bundled fixtures (dev/staging demos only)."""
    football = db.scalar(select(Sport).where(Sport.slug == "football"))
    league = db.scalar(select(League).where(League.slug == "demo-league"))
    if not league:
        league = League(sport_id=football.id, slug="demo-league", name="Demo League")
        db.add(league)
        db.flush()
    for name, short, aliases in [("North City", "NCY", ["North City FC"]), ("East United", "EUN", ["East Utd"]),
                                 ("West Rovers", "WRO", []), ("South Athletic", "SAT", ["South Ath"])]:
        if not db.scalar(select(Team).where(Team.name == name, Team.league_id == league.id)):
            db.add(Team(sport_id=football.id, league_id=league.id, name=name, short_name=short, aliases=aliases))
    db.flush()
