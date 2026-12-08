from tests.conftest import PASSWORD


def test_health(client):
    assert client.get("/health").json() == {"status": "ok"}
    r = client.get("/health/ready")
    assert r.status_code == 200 and r.json()["database"] == "ok"


def test_login_and_me(client, admin):
    r = client.post("/api/v1/auth/login", json={"email": "admin@example.com", "password": PASSWORD})
    assert r.status_code == 200
    token = r.json()["access_token"]
    me = client.get("/api/v1/me", headers={"Authorization": f"Bearer {token}"}).json()
    assert me["email"] == "admin@example.com" and "users:manage" in me["permissions"]
    assert me["publish_mode"] == "dry_run"


def test_bad_login_and_unauthenticated(client, admin):
    r = client.post("/api/v1/auth/login", json={"email": "admin@example.com", "password": "wrong"})
    assert r.status_code == 401 and r.json()["error"]["code"] == "UNAUTHENTICATED"
    r = client.get("/api/v1/stories")
    assert r.status_code == 401
    assert r.json()["error"]["request_id"]


def test_rbac_enforced_server_side(viewer, editor):
    r = viewer.post("/sources", {"name": "x", "kind": "manual"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "FORBIDDEN"
    assert viewer.get("/stories").status_code == 200
    assert editor.post("/publishing/pause", {"reason": "test pause"}).status_code == 403
    assert editor.get("/users").status_code == 403


def test_invite_flow(client, admin):
    r = admin.post("/users/invite", {"email": "new@example.com", "name": "New", "roles": ["reviewer"]})
    assert r.status_code == 201, r.text
    token = r.json()["invite_token"]
    r = client.post("/api/v1/auth/accept-invite", json={"token": token, "password": "a-long-password-1"})
    assert r.status_code == 200
    r = client.post("/api/v1/auth/accept-invite", json={"token": token, "password": "a-long-password-1"})
    assert r.status_code == 400  # single use
    events = admin.get("/audit-events", params={"action": "user.invited"}).json()["items"]
    assert len(events) == 1


def test_validation_and_malformed_errors(admin):
    r = admin.post("/sources", {"name": "", "kind": "nope"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "VALIDATION_FAILED"
    r = admin.client.post("/api/v1/sources", content=b"{not json", headers={**admin.headers,
                                                                          "Content-Type": "application/json"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "MALFORMED_REQUEST"


def test_pagination(admin):
    for i in range(30):
        assert admin.post("/sources", {"name": f"m{i}", "kind": "manual"}).status_code == 201
    first = admin.get("/sources", params={"limit": 25}).json()
    assert len(first["items"]) == 25 and first["next_cursor"]
    second = admin.get("/sources", params={"limit": 25, "cursor": first["next_cursor"]}).json()
    assert len(second["items"]) == 5 and second["next_cursor"] is None
    ids = {s["id"] for s in first["items"]} | {s["id"] for s in second["items"]}
    assert len(ids) == 30
    assert admin.get("/sources", params={"limit": 500}).status_code == 200  # clamped to 100


def test_secret_refs_only(admin):
    r = admin.post("/sources", {"name": "bad", "kind": "licensed_api", "endpoint": "https://api.example.com/x",
                                "secret_ref": "sk-live-plaintext"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "SECRET_REF_INVALID"
    r = admin.post("/sources", {"name": "ok", "kind": "licensed_api", "endpoint": "https://api.example.com/x",
                                "secret_ref": "env:DEMO_API_KEY"})
    assert r.status_code == 201 and r.json()["has_secret"] is True and "secret_ref" not in r.json()


def test_unexpected_error_envelope_keeps_request_id(admin, monkeypatch):
    from fastapi.testclient import TestClient

    from app.api.routes import me
    from app.main import app

    def boom(*a, **k):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(me, "get_flag", boom)
    with TestClient(app, raise_server_exceptions=False) as c:
        r = c.get("/api/v1/dashboard", headers={**admin.headers, "X-Request-ID": "req-abc123"})
    assert r.status_code == 500
    assert r.json()["error"] == {"code": "INTERNAL", "message": "Internal error. Quote the request_id when reporting.",
                                 "request_id": "req-abc123", "details": []}
    assert "kaboom" not in r.text
