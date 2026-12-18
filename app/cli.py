"""Operational CLI.

    python -m app.cli seed                       # roles, templates, brand, sports
    python -m app.cli create-admin EMAIL         # prompts for a password (or BOOTSTRAP_ADMIN_PASSWORD)
    python -m app.cli demo                       # fictional demo league + fixture sources (non-prod)
    python -m app.cli starter-sources            # real free feeds (BBC, Sky, ESPN, football-data.org); demo off
    python -m app.cli x-accounts                 # starter X accounts for discovery (disabled until verified)
    python -m app.cli meta-check                 # read-only Facebook/Instagram credential check (never posts)
    python -m app.cli meta-dry-run [REVISION_ID] # rehearse a Facebook/Instagram post; sends nothing
    python -m app.cli meta-connect               # register the .env Page + Instagram account for publishing
    python -m app.cli ensure-bucket              # create the S3 bucket if missing
    python -m app.cli relay                      # dispatch pending outbox events once
    python -m app.cli openapi > openapi.json     # export the OpenAPI schema
"""

from __future__ import annotations

import getpass
import json
import os
import sys

from sqlalchemy import select

from app.config import settings
from app.db import session_scope


def cmd_seed() -> None:
    from app.seed import seed_reference

    with session_scope() as db:
        seed_reference(db)
    print("reference data seeded")


def cmd_create_admin(email: str) -> None:
    from app.core.security import hash_password
    from app.domain.states import UserStatus
    from app.models import Role, User
    from app.seed import seed_reference

    password = os.environ.get("BOOTSTRAP_ADMIN_PASSWORD") or getpass.getpass("Password (min 12 chars): ")
    if len(password) < 12:
        sys.exit("password must be at least 12 characters")
    with session_scope() as db:
        seed_reference(db)
        user = db.scalar(select(User).where(User.email == email.lower()))
        if not user:
            user = User(email=email.lower(), name="Administrator")
            db.add(user)
        user.password_hash, user.status = hash_password(password), UserStatus.active
        user.roles = list(db.scalars(select(Role).where(Role.name == "admin")))
    print(f"admin {email} ready")


def cmd_demo() -> None:
    if settings.env == "prod":
        sys.exit("refusing to load demo data in prod")
    from app.models import Source, Sport
    from app.seed import seed_demo_catalog, seed_reference

    with session_scope() as db:
        seed_reference(db)
        seed_demo_catalog(db)
        football = db.scalar(select(Sport).where(Sport.slug == "football"))
        demo = [
            ("Demo licensed results", "licensed_api", "fixture://licensed_results.json", 2,
             {"store_excerpt": True, "allow_model_input": True, "commercial_use": True, "license": "demo-licence",
              "attribution": "Data: Demo Sports Data", "retention_days": 90}),
            ("Demo club news (RSS)", "rss", "fixture://sample_feed.xml", 3,
             {"store_excerpt": True, "max_excerpt_chars": 200, "allow_model_input": True,
              "attribution": "Source: Demo Club News", "retention_days": 30}),
            ("Editor submitted links", "manual", None, 3, {"allow_model_input": False}),
        ]
        for name, kind, endpoint, tier, rights in demo:
            if not db.scalar(select(Source).where(Source.name == name)):
                db.add(Source(name=name, kind=kind, endpoint=endpoint, tier=tier, sport_id=football.id,
                              rights_policy=rights, poll_seconds=180,
                              allowed_hosts=["example.com"] if kind == "manual" else []))
    print("demo catalog and fixture sources loaded")


FREE_COMPETITIONS = ["Premier League", "UEFA Champions League", "Championship", "Primera Division", "Bundesliga",
                     "Serie A", "Ligue 1", "Eredivisie", "Primeira Liga", "Campeonato Brasileiro Série A",
                     "FIFA World Cup", "European Championship"]

_NEWS_RIGHTS = {"store_excerpt": True, "max_excerpt_chars": 200, "allow_model_input": True,
                "commercial_use": False, "license": "RSS feed (personal use)", "retention_days": 30}

STARTER_SOURCES = [
    ("BBC Sport Football", "rss", "https://feeds.bbci.co.uk/sport/football/rss.xml", 2, None, 600,
     {**_NEWS_RIGHTS, "attribution": "Source: BBC Sport"}),
    ("Sky Sports Football", "rss", "https://www.skysports.com/rss/12040", 2, None, 600,
     {**_NEWS_RIGHTS, "attribution": "Source: Sky Sports"}),
    ("ESPN Soccer", "rss", "https://www.espn.com/espn/rss/soccer/news", 2, None, 600,
     {**_NEWS_RIGHTS, "attribution": "Source: ESPN"}),
    ("football-data.org results", "licensed_api", "https://api.football-data.org/v4/matches", 2,
     "env:FOOTBALL_DATA_API_KEY", 900,
     {"store_excerpt": True, "allow_model_input": True, "commercial_use": False, "retention_days": 90,
      "license": "football-data.org free tier", "attribution": "Data: football-data.org"}),
]


def cmd_starter_sources() -> None:
    from app.core.secrets import get_secret
    from app.ingest.adapters import _slug
    from app.models import League, Source, Sport
    from app.seed import seed_reference

    with session_scope() as db:
        seed_reference(db)
        football = db.scalar(select(Sport).where(Sport.slug == "football"))
        for name in FREE_COMPETITIONS:
            if not db.scalar(select(League).where(League.slug == _slug(name))):
                db.add(League(sport_id=football.id, slug=_slug(name), name=name, aliases=[]))
        for name, kind, endpoint, tier, secret_ref, poll, rights in STARTER_SOURCES:
            if db.scalar(select(Source).where(Source.endpoint == endpoint)):
                print(f"  already there: {name}")
                continue
            enabled = not secret_ref or bool(get_secret(db, secret_ref))
            db.add(Source(name=name, kind=kind, endpoint=endpoint, tier=tier, sport_id=football.id,
                          rights_policy=rights, poll_seconds=poll, secret_ref=secret_ref, enabled=enabled))
            print(f"  added: {name}" + ("" if enabled else " (off until FOOTBALL_DATA_API_KEY is in .env)"))
        for demo in db.scalars(select(Source).where(Source.name.like("Demo %"), Source.enabled.is_(True))):
            demo.enabled = False
            print(f"  turned off: {demo.name}")
    print("done. Open Sources and click Sync now on each feed.")


def cmd_x_accounts() -> None:
    """Add the starter X accounts for discovery (disabled until verified and enabled)."""
    from app.services.x_discovery import seed_default_accounts

    with session_scope() as db:
        added = seed_default_accounts(db)
    print("added: " + (", ".join("@" + a for a in added) if added else "nothing (all there already)"))
    print("Next: verify them (POST /api/v1/x/accounts/verify), then enable the ones you want.")


def cmd_ensure_bucket() -> None:
    from app.storage.base import S3Storage, get_storage

    storage = get_storage()
    if isinstance(storage, S3Storage):
        storage.ensure_bucket()
        print(f"bucket {storage.bucket} ready")
    else:
        print("local storage: nothing to do")


def cmd_relay() -> None:
    from app.workers.registry import relay

    print(f"relayed {relay()} events")


def cmd_openapi() -> None:
    from app.main import app

    print(json.dumps(app.openapi(), indent=2))


def cmd_meta_check() -> None:
    from app.services.meta_integration import check_credentials

    print(json.dumps(check_credentials(), indent=2))


def cmd_meta_connect() -> None:
    from app.services.meta_integration import connect_env_accounts

    with session_scope() as db:
        out = connect_env_accounts(db, None)
    print(json.dumps(out["accounts"], indent=2))
    if not out["accounts"]:
        print("No account registered; run meta-check for details.", file=sys.stderr)


def cmd_meta_dry_run(revision_id: str | None = None) -> None:
    import uuid

    from app.db import SessionLocal
    from app.services.meta_integration import dry_run

    with SessionLocal() as db:
        print(json.dumps(dry_run(db, uuid.UUID(revision_id) if revision_id else None), indent=2))


def main(argv: list[str]) -> None:
    if not argv:
        sys.exit(__doc__)
    cmd, *args = argv
    {"seed": cmd_seed, "create-admin": lambda: cmd_create_admin(*args), "demo": cmd_demo, "relay": cmd_relay,
     "starter-sources": cmd_starter_sources, "x-accounts": cmd_x_accounts,
     "meta-check": cmd_meta_check, "meta-connect": cmd_meta_connect,
     "meta-dry-run": lambda: cmd_meta_dry_run(*args),
     "ensure-bucket": cmd_ensure_bucket,
     "openapi": cmd_openapi}.get(cmd, lambda: sys.exit(__doc__))()


if __name__ == "__main__":
    main(sys.argv[1:])
