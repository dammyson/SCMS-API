"""OpenAI provider: request shape, response handling and errors, against a fake API (no network)."""

from __future__ import annotations

import json

import httpx
import pytest

from app.ai import llm as llm_mod
from app.ai.llm import LLMError, MockLLM, OpenAILLM
from app.db import SessionLocal
from app.models import AIRun
from tests.helpers import create_source, result_story, sync

SCHEMA = {"type": "object", "properties": {"ok": {"type": "boolean"}}}


def _client(handler) -> httpx.Client:
    return httpx.Client(base_url="https://api.test/v1", transport=httpx.MockTransport(handler))


def _reply(content, finish="stop", refusal=None, status=200):
    return httpx.Response(status, json={
        "model": "gpt-test-2026", "usage": {"prompt_tokens": 120, "completion_tokens": 40},
        "choices": [{"finish_reason": finish, "message": {"content": content, "refusal": refusal}}]})


def test_request_and_response():
    seen = {}

    def handler(req: httpx.Request):
        seen["path"], seen["body"] = req.url.path, json.loads(req.content)
        return _reply('{"ok": true}')

    res = OpenAILLM(client=_client(handler)).generate_json(
        purpose="generate", system="sys", user="usr", schema=SCHEMA, context={})
    assert seen["path"] == "/v1/chat/completions"
    body = seen["body"]
    assert [m["role"] for m in body["messages"]] == ["system", "user"]
    assert body["response_format"]["json_schema"]["schema"] == SCHEMA
    assert res.data == {"ok": True} and res.provider == "openai" and res.model == "gpt-test-2026"
    assert (res.input_tokens, res.output_tokens) == (120, 40)


@pytest.mark.parametrize(("reply", "code"), [
    (_reply(None, refusal="no"), "LLM_REFUSED"),
    (_reply('{"ok": tr', finish="length"), "LLM_TRUNCATED"),
    (_reply("not json"), "LLM_INVALID_JSON"),
    (httpx.Response(401, json={"error": {"message": "Incorrect API key"}}), "LLM_API_ERROR"),
])
def test_errors(reply, code):
    with pytest.raises(LLMError) as e:
        OpenAILLM(client=_client(lambda _r: reply)).generate_json(
            purpose="extract", system="s", user="u", schema=SCHEMA, context={})
    assert e.value.code == code


def test_rate_limit_is_retried():
    calls = []

    def handler(_req):
        calls.append(1)
        return httpx.Response(429, json={}) if len(calls) < 3 else _reply('{"ok": true}')

    res = OpenAILLM(client=_client(handler)).generate_json(
        purpose="generate", system="s", user="u", schema=SCHEMA, context={})
    assert res.data == {"ok": True} and len(calls) == 3


def test_missing_key_fails_the_call_not_construction(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr("app.core.secrets._dotenv", lambda: {})
    provider = OpenAILLM()  # constructing never fails, so ingestion keeps working
    with pytest.raises(LLMError) as e:
        provider.generate_json(purpose="generate", system="s", user="u", schema=SCHEMA, context={})
    assert e.value.code == "LLM_NOT_CONFIGURED"


def test_draft_generation_through_openai(admin, editor, monkeypatch):
    class FakeOpenAI(OpenAILLM):
        """Real OpenAI code path; the fake server answers with what the mock writer would produce."""

        def generate_json(self, **kw):
            payload = MockLLM().generate_json(**kw).data
            self.client = _client(lambda _r: _reply(json.dumps(payload)))
            return super().generate_json(**kw)

    fake = FakeOpenAI(client=_client(lambda _r: _reply("{}")))
    monkeypatch.setattr(llm_mod, "get_llm", lambda: fake)
    monkeypatch.setattr("app.services.editorial.get_llm", lambda: fake, raising=False)

    src = create_source(admin)
    sync(admin, src["id"])
    story = result_story(editor)
    r = editor.post(f"/stories/{story['id']}/drafts", {"category": "match_result", "platforms": ["x"]})
    assert r.status_code == 202, r.text
    rev = editor.get(f"/drafts/{r.json()['draft_id']}").json()["revisions"][-1]
    assert rev["variants"][0]["caption"].startswith("FT:")
    with SessionLocal() as db:
        runs = db.query(AIRun).filter(AIRun.purpose == "generate", AIRun.provider == "openai").all()
        assert runs and runs[-1].state == "succeeded" and runs[-1].output_tokens == 40
