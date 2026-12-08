# AI Sports Media — Backend

Newsroom backend built from `Sports_Media_Backend_API_Specification.docx` (v1.0). It ingests sports news
from authorised sources, groups it into stories, checks claims against evidence, drafts posts with an LLM,
renders branded graphics and publishes approved posts to X, Facebook and Instagram.

**Safety defaults:** `PUBLISH_MODE=dry_run` and `LLM_PROVIDER=mock`. In this mode nothing is sent to a
social platform or an LLM. Switch to live only after completing the go-live checklist in
[docs/runbooks.md](docs/runbooks.md#go-live-checklist).

## Stack

FastAPI · SQLAlchemy 2 + Alembic · PostgreSQL 16 · Redis · Celery (worker queues + beat) · S3-compatible
object storage (local folder or any S3-compatible service) · Pillow or Playwright rendering · Anthropic SDK (optional).

## Running locally

Needs Python 3.12+ and PostgreSQL (Postgres.app works). Redis is not needed: background work runs inside
the API process (`TASKS_EAGER=true`).

```bash
make install                      # creates .venv with dependencies
createdb -h /tmp aisocial         # local Postgres database
cp .env.example .env              # then set the values below
```

Minimum `.env`:

```
SECRET_KEY=<python -c "import secrets; print(secrets.token_urlsafe(48))">
ENCRYPTION_KEY=<python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())">
POSTGRES_HOST=localhost
POSTGRES_PORT=5432
POSTGRES_DB=aisocial
POSTGRES_USER=<your-mac-user>
POSTGRES_PASSWORD=
POSTGRES_SSL_MODE=disable
REDIS_URL=
TASKS_EAGER=true
STORAGE_BACKEND=local
```

```bash
make migrate                                                    # create tables
.venv/bin/python -m app.cli create-admin admin@example.com      # prompts for a password
make demo                                                       # optional: fictional teams + sample sources
make run                                                        # http://localhost:8000
```

API docs: http://localhost:8000/api/v1/docs. Log in with `POST /api/v1/auth/login` and send the token as
`Authorization: Bearer …`. Stop the server with Ctrl-C. `make dev` does the same with auto-reload.

To run background work in separate worker processes instead, install Redis, set `REDIS_URL` and
`TASKS_EAGER=false`, then start `make worker` and `make beat` alongside `make run`.

## Production-style setup

Run the same commands on a server with PostgreSQL and Redis, behind a TLS reverse proxy, with
`TASKS_EAGER=false` and these processes kept alive (e.g. by systemd):

- API: `.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 2`
- Workers: `make worker` (or one worker per queue group, e.g. `-Q publish` and `-Q render` separately)
- Scheduler: `make beat` (exactly one)

Use `STORAGE_BACKEND=s3` for media (`python -m app.cli ensure-bucket` creates the bucket). For HTML
templates, install Chromium with `.venv/bin/playwright install chromium` and set `RENDER_ENGINE=playwright`.
Staging and prod need separate `.env` files, databases, buckets and Redis.

## Architecture

The code is a modular monolith; each part can later be split out along its queue boundary.

| Area | Location | Notes |
|---|---|---|
| HTTP API | `app/api/routes/` | `/api/v1`, error envelope with `request_id`, cursor pagination, RBAC on every route |
| Ingestion | `app/ingest/`, `app/services/ingestion.py` | RSS, licensed JSON APIs, manual links; SSRF guard; rights policy per source |
| Stories | `app/services/clustering.py` | dedupe by canonical URL/hash, cluster by event key + entities + time window |
| Verification | `app/services/verification.py` | claims with evidence; tier-1 or two independent sources for material claims; conflicts → `disputed` |
| Drafts | `app/services/editorial.py`, `app/ai/` | LLM with JSON-schema output; immutable revisions; per-platform variants |
| Policy | `app/services/policy.py` | unsupported numbers/quotes, similarity to sources, rumour labels, limits, asset rights |
| Rendering | `app/render/` | template versions → 1:1, 4:5, 16:9 PNGs stored as assets with provenance |
| Publishing | `app/services/publishing.py`, `app/providers/` | approval bound to revision hash, leases, attempts, idempotency, reconciliation |
| Background work | `app/workers/` | transactional outbox → Celery; `BackgroundJob` rows back every `202` response |
| Ops | `app/core/`, `app/services/{analytics,automation,retention}.py` | audit log, flags, secrets, metrics, retention |

How a post gets published:

1. A source sync creates source items. They are clustered into a story and the story's claims are verified.
2. An editor creates a draft. The LLM writes per-platform variants, then policy checks and rendering run.
3. The editor submits the revision. A reviewer approves the exact content hash.
4. A publisher creates publish jobs (with an `Idempotency-Key`). Each job is claimed under a lease and
   preflighted again (pause flag, account status, approval hash, policy, quota). The attempt is recorded
   before the external call, then the job is sent.
5. A timeout or ambiguous response marks the job `unknown`. Such jobs are never retried blindly; they are
   resolved with `POST /publish-jobs/{id}/reconcile`.

### Data model

38 tables across identity, catalogue, ingestion, editorial, media, publishing and ops. The schema is in
`app/models/` and the migration is `alembic/versions/0001_initial_schema.py`. After changing a model,
run `alembic check` against PostgreSQL to confirm the migration still matches.

## API overview

All routes are under `/api/v1`. The full contract is in [docs/openapi.json](docs/openapi.json); regenerate
it with `make openapi`.

| Group | Endpoints |
|---|---|
| Auth & me | `POST /auth/login`, `POST /auth/accept-invite`, `GET /me`, `GET /dashboard` |
| Sources | `GET/POST /sources`, `GET/PATCH /sources/{id}`, `POST /sources/{id}/test`, `POST /sources/{id}/sync`, `GET/POST /source-items` |
| Stories & claims | `GET/POST /stories`, `GET/PATCH /stories/{id}`, `POST …/merge`, `…/split`, `…/verify`, `PATCH /claims/{id}`, `POST /claims/{id}/reverify` |
| Drafts & approval | `POST /stories/{id}/drafts`, `GET /drafts/{id}`, `POST /drafts/{id}/revisions`, `GET /revisions/{id}`, `POST …/render`, `…/submit`, `…/decision`, `GET /approvals` |
| Publishing | `GET/POST /publish-jobs`, `GET/PATCH /publish-jobs/{id}`, `POST …/cancel`, `…/retry`, `…/reconcile`, `POST /publishing/pause`, `/resume`, `POST /stories/{id}/corrections` |
| Accounts | `GET /social-accounts`, `POST /social-accounts/connect/{platform}`, `GET …/callback/{platform}`, `POST …/{id}/disconnect`, `…/pause`, `…/resume` |
| Media | `GET/POST /templates`, `GET/POST /assets`, `GET /assets/{id}`, `POST /assets/{id}/finalize` |
| Admin | `GET /users`, `POST /users/invite`, `PATCH /users/{id}`, `GET /roles`, `GET /audit-events`, `GET/PATCH /brand-settings`, `GET /sports`, `GET /leagues`, automation rules (`…/simulate`), `GET /analytics`, `GET /health/integrations`, `GET /jobs/{id}` |
| Health | `GET /health` (liveness), `GET /health/ready` (database and Redis) |

Roles: `admin`, `editor`, `reviewer`, `publisher`, `viewer`. Self-approval is blocked unless
`ALLOW_SELF_APPROVAL=true`.

## Configuration

See [.env.example](.env.example); every setting is documented there. Secrets are referenced as `env:NAME`
or `db:<id>` (encrypted with `ENCRYPTION_KEY`). Plaintext secrets are rejected by the API and never logged.

## CLI

`python -m app.cli seed | create-admin <email> | demo | ensure-bucket | relay | openapi`

## Tests

```bash
make test                                    # SQLite
TEST_DATABASE_URL=postgresql+psycopg://user@localhost:5432/test_db .venv/bin/python -m pytest  # PostgreSQL
make lint
```

Tests use the mock LLM and the mock provider; no external calls are made.

## Known gaps before go-live

- The X, Facebook and Instagram adapters follow the public API docs but have never been called against
  real accounts. Check scopes, Graph API version, media limits and rate limits in each developer console
  first.
- Each draft revision stores its variants as a list. The spec describes them as separate resources.
- Playwright rendering needs Chromium installed (`playwright install chromium`). Pillow is the default.
