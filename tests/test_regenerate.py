"""Regenerate one field of a draft ("New options" in Content Studio)."""

from __future__ import annotations

import pytest

from app.ai.llm import LLMProvider, LLMResult, MockLLM
from tests.helpers import create_source, result_story, sync


class Rewriter(LLMProvider):
    """Writes like the mock, then rewords the headline and captions; records the prompt it got."""

    name, model = "stub", "stub-1"

    def __init__(self):
        self.prompts: list[str] = []

    def generate_json(self, *, purpose, system, user, schema, context):
        self.prompts.append(user)
        data = MockLLM().generate_json(purpose=purpose, system=system, user=user, schema=schema,
                                       context=context).data
        data["headline"] = "A fresh headline from the facts"
        for v in data["variants"]:
            v["caption"] = "Full time and a fresh take: " + v["caption"]
        return LLMResult(data, self.name, self.model, 100, 30)


@pytest.fixture
def rewriter(monkeypatch):
    stub = Rewriter()
    monkeypatch.setattr("app.services.editorial.get_llm", lambda: stub)
    return stub


def _draft(admin, editor, platforms=("x", "instagram")):
    src = create_source(admin)
    sync(admin, src["id"])
    story = result_story(editor)
    r = editor.post(f"/stories/{story['id']}/drafts", {"category": "match_result", "platforms": list(platforms)})
    assert r.status_code == 202, r.text
    d = editor.get(f"/drafts/{r.json()['draft_id']}").json()
    return d, d["revisions"][-1]


def test_caption_only_changes_that_caption(admin, editor, rewriter):
    d, before = _draft(admin, editor)
    r = editor.post(f"/drafts/{d['id']}/regenerate", {"field": "caption:x", "expected_version": d["version"]})
    assert r.status_code == 201, r.text
    after = r.json()
    cap = {v["platform"]: v for v in after["variants"]}
    old = {v["platform"]: v for v in before["variants"]}
    assert cap["x"]["caption"].startswith("Full time and a fresh take")
    assert cap["instagram"]["caption"] == old["instagram"]["caption"]
    assert after["headline"] == before["headline"]
    assert after["number"] == before["number"] + 1
    assert "<current_text>" in rewriter.prompts[-1] and old["x"]["caption"] in rewriter.prompts[-1]


def test_headline_only(admin, editor, rewriter):
    d, before = _draft(admin, editor)
    r = editor.post(f"/drafts/{d['id']}/regenerate", {"field": "headline"})
    assert r.status_code == 201, r.text
    assert r.json()["headline"] == "A fresh headline from the facts"
    assert [v["caption"] for v in r.json()["variants"]] == [v["caption"] for v in before["variants"]]


def test_refusals(admin, editor, viewer, rewriter):
    d, _ = _draft(admin, editor, platforms=("x",))  # X-only, so it can be submitted without an image
    assert editor.post(f"/drafts/{d['id']}/regenerate", {"field": "body"}).status_code == 422
    assert editor.post(f"/drafts/{d['id']}/regenerate", {"field": "caption:instagram"}).status_code == 422
    assert viewer.post(f"/drafts/{d['id']}/regenerate", {"field": "headline"}).status_code == 403
    r = editor.post(f"/drafts/{d['id']}/regenerate", {"field": "headline", "expected_version": d["version"] - 1})
    assert r.status_code == 409
    rev = editor.get(f"/drafts/{d['id']}").json()["revisions"][-1]
    assert editor.post(f"/revisions/{rev['id']}/submit").status_code == 200
    r = editor.post(f"/drafts/{d['id']}/regenerate", {"field": "headline"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "INVALID_STATE"


def test_ai_failure_is_a_clear_message(admin, editor, monkeypatch):
    d, _ = _draft(admin, editor)
    from app.ai.llm import LLMError

    class Down(LLMProvider):
        name, model = "stub", "stub-1"

        def generate_json(self, **_kw):
            raise LLMError("rate limited", "LLM_RATE_LIMITED", transient=True)

    monkeypatch.setattr("app.services.editorial.get_llm", lambda: Down())
    r = editor.post(f"/drafts/{d['id']}/regenerate", {"field": "caption:x"})
    assert r.status_code == 503 and "busy" in r.json()["error"]["message"]
    assert len(editor.get(f"/drafts/{d['id']}").json()["revisions"]) == 1  # nothing half-saved
