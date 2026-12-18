"""Source adapters. Contract: ``fetch(cursor, since) -> FetchResult(items, next_cursor)``.

Only authorised sources are used: RSS feeds, licensed sports-data APIs and manually submitted
links. ``fixture://<file>`` endpoints read bundled mock fixtures for development and tests.
"""

from __future__ import annotations

import calendar
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import feedparser
from sqlalchemy.orm import Session

from app.core import netguard
from app.core.secrets import get_secret
from app.models import Source

FIXTURE_DIR = Path(__file__).resolve().parent.parent / "fixtures"


@dataclass
class RawItem:
    headline: str
    external_id: str | None = None
    url: str | None = None
    excerpt: str | None = None
    published_at: datetime | None = None
    item_type: str = "news"
    language: str = "en"
    event_key: str | None = None
    league: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class FetchResult:
    items: list[RawItem]
    next_cursor: str | None


class AdapterError(Exception):
    def __init__(self, message: str, transient: bool = False):
        super().__init__(message)
        self.transient = transient


def _allowlist(source: Source) -> list[str]:
    hosts = list(source.allowed_hosts or [])
    if source.endpoint and source.endpoint.startswith("http"):
        host = urlsplit(source.endpoint).hostname
        if host and host not in hosts:
            hosts.append(host)
    return hosts


def _read_fixture(endpoint: str) -> bytes:
    name = endpoint.removeprefix("fixture://")
    path = (FIXTURE_DIR / name).resolve()
    if not str(path).startswith(str(FIXTURE_DIR)) or not path.exists():
        raise AdapterError("fixture not found")
    return path.read_bytes()


def _fetch_bytes(source: Source, headers: dict | None = None, params: dict | None = None) -> bytes:
    if not source.endpoint:
        raise AdapterError("source has no endpoint")
    if source.endpoint.startswith("fixture://"):
        return _read_fixture(source.endpoint)
    try:
        return netguard.safe_get(source.endpoint, _allowlist(source), headers=headers, params=params).body
    except netguard.FetchBlocked as e:
        raise AdapterError(f"blocked: {e}") from e
    except netguard.FetchFailed as e:
        raise AdapterError(str(e), transient=e.transient) from e


def _parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
    except ValueError:
        return None


class SourceAdapter:
    def __init__(self, db: Session, source: Source):
        self.db, self.source = db, source

    def fetch(self, cursor: str | None, since: datetime | None) -> FetchResult:  # pragma: no cover
        raise NotImplementedError

    def test(self) -> dict[str, Any]:
        result = self.fetch(None, None)
        return {"ok": True, "items_visible": len(result.items)}


class RSSAdapter(SourceAdapter):
    def fetch(self, cursor, since):
        body = _fetch_bytes(self.source)
        feed = feedparser.parse(body)
        if feed.bozo and not feed.entries:
            raise AdapterError("feed could not be parsed")
        cursor_dt = _parse_dt(cursor)
        items, newest = [], cursor_dt
        for e in feed.entries:
            published = None
            if getattr(e, "published_parsed", None):
                published = datetime.fromtimestamp(calendar.timegm(e.published_parsed), UTC)  # struct is UTC
            if cursor_dt and published and published <= cursor_dt:
                continue
            if since and published and published < since:
                continue
            items.append(RawItem(
                external_id=getattr(e, "id", None) or getattr(e, "link", None),
                url=getattr(e, "link", None),
                headline=(getattr(e, "title", "") or "").strip(),
                excerpt=(getattr(e, "summary", None) or None),
                published_at=published,
                item_type=(e.get("category") or "news").lower() if hasattr(e, "get") else "news",
            ))
            if published and (newest is None or published > newest):
                newest = published
        return FetchResult(items, newest.isoformat() if newest else cursor)


class LicensedAPIAdapter(SourceAdapter):
    """Generic licensed JSON feed.

    Expected response: ``{"items": [{"id", "type", "published_at", "headline", "event_key",
    "league", "data": {...}}], "next_cursor": "..."}``. The API key is read from ``secret_ref``
    and sent as a header; it is never logged or echoed.
    """

    def fetch(self, cursor, since):
        headers = {}
        key = get_secret(self.db, self.source.secret_ref)
        if key:
            headers["Authorization"] = f"Bearer {key}"
        params = {}
        if cursor:
            params["cursor"] = cursor
        if since:
            params["since"] = since.isoformat()
        body = _fetch_bytes(self.source, headers=headers, params=params or None)
        try:
            data = json.loads(body)
        except json.JSONDecodeError as e:
            raise AdapterError("licensed feed returned invalid JSON") from e
        items = []
        for raw in data.get("items", []):
            items.append(RawItem(
                external_id=str(raw.get("id")) if raw.get("id") is not None else None,
                url=raw.get("url"),
                headline=str(raw.get("headline", "")).strip(),
                excerpt=raw.get("summary"),
                published_at=_parse_dt(raw.get("published_at")),
                item_type=str(raw.get("type", "news")),
                event_key=raw.get("event_key"),
                league=raw.get("league"),
                metadata=raw.get("data") or {},
            ))
        return FetchResult(items, data.get("next_cursor") or cursor)


def _slug(text: str) -> str:
    return "-".join("".join(ch if ch.isalnum() else " " for ch in text.lower()).split())


class FootballDataAdapter(SourceAdapter):
    """football-data.org v4 (free tier: 12 top competitions, 10 requests a minute).

    Endpoint: ``https://api.football-data.org/v4/matches`` (optionally ``?competitions=PL,CL``).
    The API key comes from ``secret_ref`` (e.g. ``env:FOOTBALL_DATA_API_KEY``) and is sent as
    ``X-Auth-Token``. Finished matches become ``match_result`` records and upcoming ones ``fixture``
    records, the same structured shape as the generic licensed feed, so a tier 1-2 source verifies
    them. Re-syncing is safe: each match's result and fixture have stable ids, so repeats are skipped.
    """

    HOST = "api.football-data.org"
    DAYS_BACK, DAYS_AHEAD = 2, 3  # the API allows at most 10 days per request

    def fetch(self, cursor, since):
        key = get_secret(self.db, self.source.secret_ref)
        if not key:
            raise AdapterError("football-data.org needs an API key: set FOOTBALL_DATA_API_KEY in .env")
        today = datetime.now(UTC).date()
        params = {"dateFrom": (today - timedelta(days=self.DAYS_BACK)).isoformat(),
                  "dateTo": (today + timedelta(days=self.DAYS_AHEAD)).isoformat()}
        body = _fetch_bytes(self.source, headers={"X-Auth-Token": key}, params=params)
        try:
            data = json.loads(body)
        except json.JSONDecodeError as e:
            raise AdapterError("football-data.org returned invalid JSON") from e
        items = []
        for m in data.get("matches", []):
            item = self._item(m)
            if item:
                items.append(item)
        return FetchResult(items, cursor)

    @staticmethod
    def _item(m: dict) -> RawItem | None:
        home, away, comp = m.get("homeTeam") or {}, m.get("awayTeam") or {}, m.get("competition") or {}
        h = home.get("shortName") or home.get("name")
        a = away.get("shortName") or away.get("name")
        kickoff = _parse_dt(m.get("utcDate"))
        if not (m.get("id") and h and a and kickoff):
            return None
        competition = comp.get("name") or ""
        league = _slug(competition) or None
        event_key = f"{league or 'football'}:{kickoff.date().isoformat()}:{_slug(h)}:{_slug(a)}"
        base = {"home_team": h, "away_team": a, "competition": competition,
                "home_team_id": f"fd:{home.get('id')}", "away_team_id": f"fd:{away.get('id')}",
                "provider": "football-data.org", "match_id": m["id"]}
        if m.get("status") == "FINISHED":
            ft = (m.get("score") or {}).get("fullTime") or {}
            if ft.get("home") is None or ft.get("away") is None:
                return None
            duration = (m.get("score") or {}).get("duration") or "REGULAR"
            status = {"EXTRA_TIME": "AET", "PENALTY_SHOOTOUT": "PENS"}.get(duration, "FT")
            return RawItem(
                external_id=f"fd-{m['id']}-ft", headline=f"{h} {ft['home']}-{ft['away']} {a} ({status})",
                published_at=_parse_dt(m.get("lastUpdated")) or kickoff, item_type="match_result",
                event_key=event_key, league=league,
                metadata={**base, "home_score": int(ft["home"]), "away_score": int(ft["away"]), "status": status})
        if m.get("status") in ("SCHEDULED", "TIMED"):
            return RawItem(
                external_id=f"fd-{m['id']}-fixture", headline=f"{h} v {a} preview",
                published_at=_parse_dt(m.get("lastUpdated")) or datetime.now(UTC), item_type="fixture",
                event_key=event_key, league=league,
                metadata={**base, "kickoff": kickoff.isoformat().replace("+00:00", "Z"),
                          **({"venue": m["venue"]} if m.get("venue") else {})})
        return None  # live, postponed or cancelled: wait for a final result


class ManualAdapter(SourceAdapter):
    def fetch(self, cursor, since):
        return FetchResult([], cursor)

    def test(self):
        return {"ok": True, "items_visible": 0, "note": "manual sources are fed via POST /source-items"}


class XAccountAdapter(SourceAdapter):
    """Sources of kind ``x`` are collected by X discovery (app/services/x_discovery.py), which
    tracks per-account cursors, spending and rate limits. The generic sync doesn't call X."""

    def fetch(self, cursor, since):
        raise AdapterError("X accounts are collected by X discovery: use POST /x/discovery/run")

    def test(self):
        return {"ok": True, "items_visible": 0, "note": "verify X accounts with POST /x/accounts/verify"}


ADAPTERS = {"rss": RSSAdapter, "licensed_api": LicensedAPIAdapter, "manual": ManualAdapter,
            "x": XAccountAdapter}


def get_adapter(db: Session, source: Source) -> SourceAdapter:
    if source.kind == "licensed_api" and source.endpoint and \
            urlsplit(source.endpoint).hostname == FootballDataAdapter.HOST:
        return FootballDataAdapter(db, source)
    cls = ADAPTERS.get(source.kind)
    if not cls:
        raise AdapterError(f"no adapter for kind {source.kind}")
    return cls(db, source)
