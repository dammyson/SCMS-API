"""football-data.org connector: finished matches become verified results, upcoming ones fixtures."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from app.ingest import adapters
from tests.helpers import create_source

KICKOFF = (datetime.now(UTC) - timedelta(days=1)).replace(hour=15, minute=0, second=0, microsecond=0)
LATER = (datetime.now(UTC) + timedelta(days=2)).replace(hour=19, minute=45, second=0, microsecond=0)


def _match(mid, status, home, away, when, ft=(None, None), duration="REGULAR"):
    return {"id": mid, "utcDate": when.isoformat().replace("+00:00", "Z"), "status": status,
            "lastUpdated": when.isoformat().replace("+00:00", "Z"),
            "competition": {"id": 2021, "name": "Premier League", "code": "PL"},
            "homeTeam": {"id": 57, "name": f"{home} FC", "shortName": home},
            "awayTeam": {"id": 61, "name": f"{away} FC", "shortName": away},
            "score": {"duration": duration, "fullTime": {"home": ft[0], "away": ft[1]}}}


PAYLOAD = {"matches": [
    _match(1, "FINISHED", "Harbor", "Lakeside", KICKOFF, (3, 1)),
    _match(2, "TIMED", "Westbrook", "Riverside", LATER),
    _match(3, "IN_PLAY", "Northgate", "Eastfield", KICKOFF, (1, 0)),
    _match(4, "POSTPONED", "Southport", "Midvale", LATER),
]}


@pytest.fixture
def fake_api(monkeypatch):
    seen = {}

    def fake_fetch(source, headers=None, params=None):
        seen.update(endpoint=source.endpoint, headers=headers, params=params)
        return json.dumps(PAYLOAD).encode()

    monkeypatch.setattr(adapters, "_fetch_bytes", fake_fetch)
    return seen


def _source(admin):
    return create_source(admin, name="football-data.org results",
                         endpoint="https://api.football-data.org/v4/matches", secret_ref="env:FOOTBALL_DATA_API_KEY")


def test_results_are_verified_and_draftable(admin, editor, fake_api, monkeypatch):
    monkeypatch.setenv("FOOTBALL_DATA_API_KEY", "test-key")
    src = _source(admin)
    r = admin.post(f"/sources/{src['id']}/sync")
    job = admin.get(f"/jobs/{r.json()['job_id']}").json()
    assert job["state"] == "succeeded", job
    assert job["result"]["items_new"] == 2  # result + fixture; live and postponed matches wait
    assert fake_api["headers"] == {"X-Auth-Token": "test-key"}
    assert set(fake_api["params"]) == {"dateFrom", "dateTo"}

    results = editor.get("/stories", params={"category": "match_result"}).json()["items"]
    story = next(s for s in results if "Harbor" in s["title"])
    detail = editor.get(f"/stories/{story['id']}").json()
    assert detail["state"] == "verified"
    score = next(c for c in detail["claims"] if c["claim_type"] == "score")
    assert score["status"] == "verified"
    assert score["value_json"]["home_score"] == 3 and score["value_json"]["competition"] == "Premier League"
    r = editor.post(f"/stories/{story['id']}/drafts", {"category": "match_result", "platforms": ["x"]})
    assert r.status_code == 202, r.text

    # Syncing again adds nothing new.
    r = admin.post(f"/sources/{src['id']}/sync")
    assert admin.get(f"/jobs/{r.json()['job_id']}").json()["result"]["items_new"] == 0


def test_missing_key_is_a_clear_error(admin, fake_api, monkeypatch):
    monkeypatch.delenv("FOOTBALL_DATA_API_KEY", raising=False)
    monkeypatch.setattr("app.core.secrets._dotenv", lambda: {})
    src = _source(admin)
    r = admin.post(f"/sources/{src['id']}/test")
    assert "FOOTBALL_DATA_API_KEY" in r.text


def test_item_mapping():
    res = adapters.FootballDataAdapter._item(_match(9, "FINISHED", "A", "B", KICKOFF, (2, 2), "PENALTY_SHOOTOUT"))
    assert res.item_type == "match_result" and res.headline == "A 2-2 B (PENS)"
    assert res.league == "premier-league" and res.metadata["status"] == "PENS"
    fx = adapters.FootballDataAdapter._item(_match(10, "SCHEDULED", "A", "B", LATER))
    assert fx.item_type == "fixture" and fx.metadata["kickoff"].endswith("Z") and fx.external_id == "fd-10-fixture"
    assert adapters.FootballDataAdapter._item(_match(11, "CANCELLED", "A", "B", LATER)) is None
