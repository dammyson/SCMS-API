PY ?= .venv/bin/python

.PHONY: install run dev test lint migrate seed demo openapi worker beat

install:
	python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt

run:  ## API on http://localhost:8000 using .env (no Redis needed when TASKS_EAGER=true)
	$(PY) -m uvicorn app.main:app --host 127.0.0.1 --port 8000

dev:  ## API with background work run inline (single process; uses the POSTGRES_* settings)
	TASKS_EAGER=true $(PY) -m uvicorn app.main:app --reload

test:
	$(PY) -m pytest

lint:
	.venv/bin/ruff check app tests

migrate:
	.venv/bin/alembic upgrade head

seed:
	$(PY) -m app.cli seed

demo:
	$(PY) -m app.cli demo

openapi:
	$(PY) -m app.cli openapi > docs/openapi.json

worker:
	.venv/bin/celery -A app.workers.tasks worker -Q default,ingest,normalize,research,verify,generate,render,publish,analytics -l INFO

beat:
	.venv/bin/celery -A app.workers.tasks beat -l INFO
