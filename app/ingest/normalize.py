"""Normalization: canonical URLs, hashes, rights, entity mapping (provider IDs before aliases)."""

from __future__ import annotations

import html
import re
import uuid
from dataclasses import dataclass
from datetime import timedelta
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.security import sha256_hex
from app.ingest.adapters import RawItem
from app.models import ExternalId, League, Player, Source, Team
from app.models.base import utcnow

_TRACKING = re.compile(r"^(utm_|fbclid|gclid|mc_|ref$|ref_src$|cmpid$)", re.I)
_TAGS = re.compile(r"<[^>]+>")
_WS = re.compile(r"\s+")
_WORD = re.compile(r"[a-z0-9]+")


def canonical_url(url: str | None) -> str | None:
    if not url:
        return None
    p = urlsplit(url.strip())
    q = urlencode(sorted((k, v) for k, v in parse_qsl(p.query) if not _TRACKING.match(k)))
    path = p.path.rstrip("/") or "/"
    return urlunsplit((p.scheme.lower(), (p.hostname or "").lower() + (f":{p.port}" if p.port else ""),
                       path, q, ""))


def clean_text(text: str | None) -> str:
    if not text:
        return ""
    return _WS.sub(" ", html.unescape(_TAGS.sub(" ", text))).strip()


def normalize_headline(text: str) -> str:
    return " ".join(_WORD.findall(clean_text(text).lower()))


def tokens(text: str) -> set[str]:
    stop = {"the", "a", "an", "of", "to", "in", "on", "for", "and", "at", "vs", "v", "as", "is", "with", "by"}
    return {t for t in _WORD.findall(text.lower()) if t not in stop and len(t) > 1}


def jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


@dataclass
class Normalized:
    external_id: str | None
    canonical_url: str | None
    content_hash: str
    family_key: str
    headline: str
    excerpt: str | None
    rights: dict
    retention_until: object
    entities: dict
    league_id: uuid.UUID | None
    meta: dict



EXTERNAL_ID_MAX = 256  # source_items.external_id column size


def _fit_external_id(ext: str | None) -> str | None:
    """Feeds such as BBC use long tracking URLs as item ids; keep them unique and stable but short."""
    if ext and len(ext) > EXTERNAL_ID_MAX:
        return "sha256:" + sha256_hex(ext)
    return ext

def compute_rights(source: Source) -> tuple[dict, object]:
    policy = source.rights_policy or {}
    rights = {
        "store_excerpt": bool(policy.get("store_excerpt", False)),
        "max_excerpt_chars": int(policy.get("max_excerpt_chars", 280)),
        "allow_model_input": bool(policy.get("allow_model_input", False)),
        "commercial_use": bool(policy.get("commercial_use", False)),
        "attribution": policy.get("attribution") or f"Source: {source.name}",
        "license": policy.get("license", "unspecified"),
    }
    days = policy.get("retention_days")
    retention_until = utcnow() + timedelta(days=int(days)) if days else None
    return rights, retention_until


def _alias_patterns(names: list[str]) -> list[re.Pattern]:
    return [re.compile(r"(?<![a-z0-9])" + re.escape(n.lower()) + r"(?![a-z0-9])") for n in names if n]


def map_entities(db: Session, source: Source, raw: RawItem) -> tuple[dict, uuid.UUID | None]:
    """Resolve teams/players/league. Provider IDs win; aliases are the fallback."""
    provider = f"source:{source.id}"
    teams: list[str] = []
    players: list[str] = []
    league_id = None

    def by_external(entity_type: str, ext: str | None):
        if not ext:
            return None
        row = db.scalar(select(ExternalId).where(
            ExternalId.provider.in_([provider, source.name]), ExternalId.entity_type == entity_type,
            ExternalId.external_id == str(ext)))
        return row.entity_id if row else None

    md = raw.metadata or {}
    for key in ("home_team_id", "away_team_id", "team_id", "from_team_id", "to_team_id"):
        tid = by_external("team", md.get(key))
        if tid and str(tid) not in teams:
            teams.append(str(tid))
    pid = by_external("player", md.get("player_id"))
    if pid:
        players.append(str(pid))
    league_id = by_external("league", md.get("league_id"))

    text = " ".join(filter(None, [raw.headline, raw.excerpt or "", md.get("home_team", ""), md.get("away_team", ""),
                                  md.get("player", ""), md.get("from_team", ""), md.get("to_team", "")])).lower()
    q = select(Team)
    if source.sport_id:
        q = q.where(Team.sport_id == source.sport_id)
    for team in db.scalars(q):
        if str(team.id) in teams:
            continue
        if any(p.search(text) for p in _alias_patterns([team.name, team.short_name or "", *(team.aliases or [])])):
            teams.append(str(team.id))
    pq = select(Player)
    if source.sport_id:
        pq = pq.where(Player.sport_id == source.sport_id)
    for player in db.scalars(pq):
        if str(player.id) not in players and any(
                p.search(text) for p in _alias_patterns([player.name, *(player.aliases or [])])):
            players.append(str(player.id))
    if not league_id and raw.league:
        lq = select(League).where(League.slug == raw.league.lower())
        if source.sport_id:
            lq = lq.where(League.sport_id == source.sport_id)
        lg = db.scalar(lq)
        league_id = lg.id if lg else None
    return {"teams": teams, "players": players}, league_id


def normalize(db: Session, source: Source, raw: RawItem) -> Normalized:
    headline = clean_text(raw.headline)[:500]
    curl = canonical_url(raw.url)
    rights, retention_until = compute_rights(source)
    excerpt = None
    if rights["store_excerpt"] and raw.excerpt:
        excerpt = clean_text(raw.excerpt)[: rights["max_excerpt_chars"]]
    norm_head = normalize_headline(headline)
    key_material = raw.external_id or curl or norm_head
    content_hash = sha256_hex(f"{key_material}|{norm_head}")
    # Syndicated copies (same wording, different outlets) share one family.
    family_key = sha256_hex(norm_head)[:32] if norm_head else content_hash[:32]
    entities, league_id = map_entities(db, source, raw)
    return Normalized(
        external_id=_fit_external_id(raw.external_id), canonical_url=curl, content_hash=content_hash,
        family_key=family_key,
        headline=headline, excerpt=excerpt, rights=rights, retention_until=retention_until,
        entities=entities, league_id=league_id, meta=raw.metadata or {},
    )
