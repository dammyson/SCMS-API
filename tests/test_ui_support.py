"""Endpoints the newsroom UI needs beyond the core spec: invite preview, drafts list, CORS."""

from tests.helpers import approved_revision


def test_invite_preview(client, admin):
    r = admin.post("/users/invite", {"email": "new@example.com", "name": "New Person", "roles": ["reviewer"]})
    token = r.json()["invite_token"]
    r = client.get(f"/api/v1/auth/invites/{token}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["email"] == "new@example.com" and body["roles"] == ["reviewer"]
    assert body["name"] == "New Person" and body["invited_by"] == "admin"

    assert client.get("/api/v1/auth/invites/not-a-real-token-123").status_code == 404
    client.post("/api/v1/auth/accept-invite", json={"token": token, "password": "a-long-password-1"})
    assert client.get(f"/api/v1/auth/invites/{token}").status_code == 404  # token hash cleared once used
    joined = next(u for u in admin.get("/users").json()["items"] if u["email"] == "new@example.com")
    assert joined["status"] == "active" and joined["last_login_at"]  # accepting counts as signing in


def test_drafts_list_newest_first_with_latest_revision(admin, editor, reviewer):
    rev = approved_revision(admin, editor, reviewer)
    r = editor.get("/drafts")
    assert r.status_code == 200, r.text
    items = r.json()["items"]
    assert len(items) == 1
    assert items[0]["id"] == rev["draft_id"]
    assert items[0]["latest_revision"]["id"] == rev["id"]
    assert items[0]["latest_revision"]["state"] == "approved"
    assert editor.get("/drafts", params={"story_id": items[0]["story_id"]}).json()["items"]
    assert editor.get("/drafts", params={"story_id": rev["draft_id"]}).json()["items"] == []


def test_drafts_list_requires_auth(client):
    assert client.get("/api/v1/drafts").status_code == 401


def test_cors_headers_only_for_configured_origins(client, monkeypatch):
    from fastapi.testclient import TestClient

    from app.config import settings
    from app.main import create_app

    monkeypatch.setattr(settings, "cors_origins", ["http://localhost:5173"])
    with TestClient(create_app()) as c:
        pre = {"Origin": "http://localhost:5173", "Access-Control-Request-Method": "GET",
               "Access-Control-Request-Headers": "authorization"}
        r = c.options("/api/v1/me", headers=pre)
        assert r.status_code == 200
        assert r.headers["access-control-allow-origin"] == "http://localhost:5173"
        r = c.options("/api/v1/me", headers={**pre, "Origin": "https://evil.example"})
        assert "access-control-allow-origin" not in r.headers
    # default: no CORS
    r = client.get("/health", headers={"Origin": "http://localhost:5173"})
    assert "access-control-allow-origin" not in r.headers


def test_items_carry_their_story(admin, editor):
    from tests.helpers import create_source, sync

    src = create_source(admin)
    sync(admin, src["id"])
    items = editor.get("/source-items").json()["items"]
    clustered = [i for i in items if i["status"] == "clustered"]
    assert clustered and all(i["story_id"] for i in clustered)
    one = editor.get(f"/source-items/{clustered[0]['id']}").json()
    assert one["story_id"] == clustered[0]["story_id"]
    story = editor.get(f"/stories/{one['story_id']}").json()
    assert clustered[0]["id"] in [i["id"] for i in story["items"]]


def test_user_version_is_exposed_for_role_changes(admin):
    r = admin.post("/users/invite", {"email": "pub@example.com", "name": "Pub", "roles": ["reviewer"]})
    user = r.json()["user"]
    listed = next(u for u in admin.get("/users").json()["items"] if u["id"] == user["id"])
    r = admin.client.patch(f"/api/v1/users/{user['id']}", json={"expected_version": listed["version"],
                                                              "roles": ["reviewer", "publisher"]},
                           headers=admin.headers)
    assert r.status_code == 200, r.text
    assert sorted(r.json()["roles"]) == ["publisher", "reviewer"]
    assert r.json()["version"] == listed["version"] + 1
