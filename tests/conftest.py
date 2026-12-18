from __future__ import annotations

import os
import tempfile

_tmp = tempfile.mkdtemp(prefix="aisocial-test-")
os.environ.update({
    "ENV": "test",
    "DATABASE_URL": os.environ.get("TEST_DATABASE_URL", f"sqlite:///{_tmp}/test.db"),
    "TASKS_EAGER": "true",
    "LOG_JSON": "false",
    "LOG_LEVEL": "WARNING",
    "LOCAL_STORAGE_PATH": f"{_tmp}/storage",
    "SECRET_KEY": "test-secret-key-0123456789abcdefghijkl",
    "REDIS_URL": "",
    "LLM_PROVIDER": "mock",
    "PUBLISH_MODE": "dry_run",
    "RENDER_ENGINE": "pillow",
    "CARD_DESIGNS_DIR": "",  # tests never launch Chromium; card tests stub it
    "AUTOMATION_AUTO_PUBLISH_ENABLED": "false",
    "X_BEARER_TOKEN": "",  # X discovery tests use a fake X API
    "X_DISCOVERY_ENABLED": "false",
    "PUBLISH_BACKOFF_BASE_SECONDS": "1",
    # never let a developer .env point tests at a real provider
    "OAUTH_LIVE_PLATFORMS": "[]",
    "PUBLISH_LIVE_PLATFORMS": "[]",
    "X_CLIENT_ID": "",
    "X_REDIRECT_URI": "",
    "CLOUDINARY_CLOUD_NAME": "",
    "CLOUDINARY_API_KEY": "",
    "CLOUDINARY_API_SECRET": "",
    "CLOUDINARY_FOLDER": "",
    "FACEBOOK_PAGE_ID": "",
    "INSTAGRAM_ACCOUNT_ID": "",
    "META_APP_ID": "",
})

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app.core.redis import get_redis  # noqa: E402
from app.core.security import create_access_token, hash_password  # noqa: E402
from app.db import SessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Base, Role, User  # noqa: E402
from app.providers.mock import MockProvider  # noqa: E402
from app.seed import seed_demo_catalog, seed_reference  # noqa: E402

PASSWORD = "correct-horse-battery"


@pytest.fixture(autouse=True)
def fresh_db():
    with engine.begin() as conn:
        if engine.dialect.name == "sqlite":  # revisions <-> ai_runs is a FK cycle
            conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
        Base.metadata.drop_all(conn)
        if engine.dialect.name == "sqlite":
            conn.exec_driver_sql("PRAGMA foreign_keys=ON")
    Base.metadata.create_all(engine)
    with SessionLocal() as db:
        seed_reference(db)
        seed_demo_catalog(db)
        db.commit()
    MockProvider.reset()
    get_redis.cache_clear()
    yield


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def make_user(email: str, *roles: str) -> User:
    with SessionLocal() as db:
        u = User(email=email, name=email.split("@")[0], status="active", password_hash=hash_password(PASSWORD))
        u.roles = list(db.scalars(select(Role).where(Role.name.in_(roles))))
        db.add(u)
        db.commit()
        db.refresh(u)
        return u


class Actor:
    def __init__(self, client: TestClient, user: User):
        self.client, self.user = client, user
        self.headers = {"Authorization": f"Bearer {create_access_token(user.id)}"}

    def get(self, url, **kw):
        return self.client.get("/api/v1" + url, headers={**self.headers, **kw.pop("headers", {})}, **kw)

    def post(self, url, json=None, **kw):
        return self.client.post("/api/v1" + url, json=json, headers={**self.headers, **kw.pop("headers", {})}, **kw)

    def patch(self, url, json=None, **kw):
        return self.client.patch("/api/v1" + url, json=json, headers={**self.headers, **kw.pop("headers", {})}, **kw)


@pytest.fixture
def admin(client):
    return Actor(client, make_user("admin@example.com", "admin"))


@pytest.fixture
def editor(client):
    return Actor(client, make_user("editor@example.com", "editor"))


@pytest.fixture
def reviewer(client):
    return Actor(client, make_user("reviewer@example.com", "reviewer"))


@pytest.fixture
def publisher(client):
    return Actor(client, make_user("publisher@example.com", "publisher"))


@pytest.fixture
def viewer(client):
    return Actor(client, make_user("viewer@example.com", "viewer"))
