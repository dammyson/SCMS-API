"""Sports catalog editing (leagues, teams, players, aliases) and asset rights edits."""

from tests.helpers import football_id
from tests.test_assets import _png_with_metadata, _upload


def test_league_team_player_crud_and_alias_cleanup(admin, viewer):
    sport = football_id()
    r = admin.post("/leagues", {"sport_id": sport, "name": "Coastal Cup",
                                "aliases": [" Coastal  Cup ", "coastal cup", "CC"]})
    assert r.status_code == 201, r.text
    league = r.json()
    assert league["slug"] == "coastal-cup" and league["aliases"] == ["Coastal Cup", "CC"]
    r = admin.post("/teams", {"sport_id": sport, "league_id": league["id"], "name": "Harbour FC",
                              "short_name": "HFC", "aliases": ["Harbour"]})
    assert r.status_code == 201, r.text
    team = r.json()
    assert admin.post("/teams", {"sport_id": sport, "league_id": league["id"], "name": "Harbour FC"}).status_code == 409
    r = admin.patch(f"/teams/{team['id']}", {"aliases": ["Harbour", "The Gulls"]})
    assert r.status_code == 200 and r.json()["aliases"] == ["Harbour", "The Gulls"]
    assert [t["name"] for t in admin.get("/teams", params={"league_id": league["id"]}).json()] == ["Harbour FC"]
    r = admin.post("/players", {"sport_id": sport, "team_id": team["id"], "name": "Sam Reyes",
                                "aliases": ["S. Reyes"]})
    assert r.status_code == 201, r.text
    assert admin.patch(f"/leagues/{league['id']}", {"name": "Coastal Cup 2027"}).json()["name"] == "Coastal Cup 2027"
    # read for everyone, write for catalog managers only
    assert viewer.get("/teams").status_code == 200
    assert viewer.post("/teams", {"sport_id": sport, "name": "Nope"}).status_code == 403


def test_asset_rights_edit_and_clearance_rules(editor):
    aid = _upload(editor, _png_with_metadata(), rights={"license": "agency"})
    a = editor.post(f"/assets/{aid}/finalize", {"clearance": "pending"}).json()
    r = editor.patch(f"/assets/{aid}", {"expected_version": a["version"], "clearance": "cleared"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "RIGHTS_INCOMPLETE"
    r = editor.patch(f"/assets/{aid}", {"expected_version": a["version"], "credit": "Photo: Agency",
                                        "rights_scope": {"holder": "Agency Ltd", "commercial": True},
                                        "clearance": "cleared"})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["clearance"] == "cleared" and out["credit"] == "Photo: Agency"
    assert out["rights_scope"] == {"license": "agency", "holder": "Agency Ltd", "commercial": True}
    stale = editor.patch(f"/assets/{aid}", {"expected_version": a["version"], "alt_text": "x"})
    assert stale.status_code == 409
