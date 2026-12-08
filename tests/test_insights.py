"""Usage & Cost, Integration Health rates and Analytics details (no network)."""

from __future__ import annotations

from app.config import settings
from app.db import SessionLocal
from app.models import AIRun
from app.models.base import utcnow
from tests.helpers import approved_revision, connect, publish


def _runs(*rows):
    with SessionLocal() as db:
        for purpose, state, tin, tout in rows:
            db.add(AIRun(purpose=purpose, provider="openai", model="gpt-test", prompt_version="t", state=state,
                         input_tokens=tin, output_tokens=tout, input_evidence_ids=[], started_at=utcnow()))
        db.commit()


def test_usage_costs_tokens_at_configured_prices_and_budget(admin, monkeypatch):
    monkeypatch.setattr(settings, "llm_input_cost_per_mtok", 1.0)
    monkeypatch.setattr(settings, "llm_output_cost_per_mtok", 10.0)
    monkeypatch.setattr(settings, "llm_monthly_budget_usd", 2.0)
    _runs(("generate", "succeeded", 1_000_000, 50_000), ("regenerate", "succeeded", 200_000, 0),
          ("extract", "failed", 0, 0))
    r = admin.get("/usage", params={"months": 3})
    assert r.status_code == 200, r.text
    u = r.json()
    cur = u["this_month"]
    assert cur["ai_runs"] == 3 and cur["ai_failed"] == 1
    assert round(cur["ai_cost"], 4) == 1.7  # 1.2M in at $1 + 50k out at $10
    assert u["budgets"]["ai_cost"]["limit"] == 2.0 and round(u["budgets"]["ai_cost"]["used_percent"]) == 85
    assert u["budgets"]["renders"] is None  # no render budget set
    assert [p["purpose"] for p in u["by_purpose"]][0] == "generate"
    assert len(u["monthly"]) == 3 and u["monthly"][-1]["month"] == cur["month"]
    assert sum(d["runs"] for d in u["daily"]) == 3
    assert u["model"]["input_cost_per_mtok"] == 1.0


def test_usage_needs_analytics_permission(admin, client):
    assert client.get("/api/v1/usage").status_code == 401


def test_health_rates_and_analytics_details(admin, editor, reviewer, publisher):
    rev = approved_revision(admin, editor, reviewer, platforms=("x", "instagram"))
    accts = [connect(admin, p) for p in ("x", "instagram")]
    assert publish(publisher, rev["id"], [a["id"] for a in accts]).status_code == 202
    h = admin.get("/health/integrations").json()["rates"]
    by = {p["platform"]: p for p in h["platforms"]}
    assert by["x"]["published"] == 1 and by["instagram"]["published"] == 1
    assert any(j["kind"] for j in h["jobs"]) and "media_host" in h

    assert admin.post("/analytics/refresh").status_code == 200
    posts = admin.get("/analytics").json()["posts"]
    assert len(posts) == 2
    ig = next(p for p in posts if p["platform"] == "instagram")
    assert ig["headline"] == rev["headline"] and ig["template"] == "Full time score"
