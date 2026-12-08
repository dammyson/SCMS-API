"""LLM provider abstraction. The model is a bounded worker: it returns schema-validated JSON and
never triggers outbound actions. Everything it produces is checked again by deterministic policy.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from app.config import settings


class LLMError(Exception):
    def __init__(self, message: str, code: str = "LLM_ERROR", transient: bool = False):
        super().__init__(message)
        self.code, self.transient = code, transient


@dataclass
class LLMResult:
    data: dict[str, Any]
    provider: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0

    @property
    def estimated_cost(self) -> float:
        return round(self.input_tokens / 1e6 * settings.llm_input_cost_per_mtok
                     + self.output_tokens / 1e6 * settings.llm_output_cost_per_mtok, 6)


class LLMProvider:
    name = "base"
    model = "none"

    def generate_json(self, *, purpose: str, system: str, user: str, schema: dict,
                      context: dict[str, Any]) -> LLMResult:  # pragma: no cover
        raise NotImplementedError


class AnthropicLLM(LLMProvider):
    name = "anthropic"

    def __init__(self):
        import anthropic

        self._anthropic = anthropic
        # Credentials: ANTHROPIC_API_KEY (or another SDK-supported credential source) in the env.
        self.client = anthropic.Anthropic(max_retries=2, timeout=120.0)
        self.model = settings.llm_model

    def generate_json(self, *, purpose, system, user, schema, context):
        a = self._anthropic
        try:
            resp = self.client.beta.messages.create(
                model=self.model,
                max_tokens=settings.llm_max_tokens,
                system=system,
                messages=[{"role": "user", "content": user}],
                output_config={"effort": settings.llm_effort,
                               "format": {"type": "json_schema", "schema": schema}},
                # Server-side refusal fallback: routes a policy decline to the default fallback model.
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
            )
        except a.RateLimitError as e:
            raise LLMError("model rate limited", "LLM_RATE_LIMITED", transient=True) from e
        except a.APIStatusError as e:
            raise LLMError(f"model API error {e.status_code}", "LLM_API_ERROR",
                           transient=e.status_code >= 500) from e
        except a.APIConnectionError as e:
            raise LLMError("model API unreachable", "LLM_UNREACHABLE", transient=True) from e

        if resp.stop_reason == "refusal":
            raise LLMError("model declined the request", "LLM_REFUSED")
        if resp.stop_reason == "max_tokens":
            raise LLMError("model output truncated", "LLM_TRUNCATED")
        text = next((b.text for b in resp.content if b.type == "text"), None)
        if text is None:
            raise LLMError("model returned no text", "LLM_EMPTY")
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            raise LLMError("model returned invalid JSON", "LLM_INVALID_JSON") from e
        return LLMResult(data=data, provider=self.name, model=resp.model,
                         input_tokens=resp.usage.input_tokens, output_tokens=resp.usage.output_tokens)


class OpenAILLM(LLMProvider):
    """OpenAI Chat Completions with a JSON-schema response format, over plain HTTPS.

    Key: OPENAI_API_KEY (environment or .env). Model: OPENAI_MODEL. The key is sent only in the
    Authorization header and never logged.
    """

    name = "openai"

    def __init__(self, client=None):
        import httpx

        from app.core.secrets import get_secret

        self._httpx = httpx
        self.model = settings.openai_model
        self.client = client
        if client is None:
            key = get_secret(None, "env:OPENAI_API_KEY")
            if key:  # checked again per call, so a missing key fails one AI step, not the caller
                self.client = httpx.Client(
                    base_url=settings.openai_base_url.rstrip("/"), timeout=120.0,
                    headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})

    def generate_json(self, *, purpose, system, user, schema, context):
        if self.client is None:
            raise LLMError("OPENAI_API_KEY is not set", "LLM_NOT_CONFIGURED")
        body = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "response_format": {"type": "json_schema",
                                "json_schema": {"name": f"{purpose}_output", "schema": schema, "strict": False}},
            "max_completion_tokens": settings.llm_max_tokens,
        }
        resp = None
        for attempt in range(3):
            try:
                resp = self.client.post("/chat/completions", json=body)
            except self._httpx.HTTPError as e:
                if attempt == 2:
                    raise LLMError("model API unreachable", "LLM_UNREACHABLE", transient=True) from e
                continue
            if resp.status_code == 429 or resp.status_code >= 500:
                if attempt == 2:
                    code = "LLM_RATE_LIMITED" if resp.status_code == 429 else "LLM_API_ERROR"
                    raise LLMError(f"model API error {resp.status_code}", code, transient=True)
                continue
            break
        if resp.status_code >= 400:
            try:
                detail = resp.json().get("error", {}).get("message", "")[:200]
            except ValueError:
                detail = ""
            raise LLMError(f"model API error {resp.status_code}: {detail}".strip(": "), "LLM_API_ERROR")
        out = resp.json()
        choice = (out.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        if msg.get("refusal"):
            raise LLMError("model declined the request", "LLM_REFUSED")
        if choice.get("finish_reason") == "length":
            raise LLMError("model output truncated", "LLM_TRUNCATED")
        text = msg.get("content")
        if not text:
            raise LLMError("model returned no text", "LLM_EMPTY")
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            raise LLMError("model returned invalid JSON", "LLM_INVALID_JSON") from e
        usage = out.get("usage") or {}
        return LLMResult(data=data, provider=self.name, model=out.get("model", self.model),
                         input_tokens=int(usage.get("prompt_tokens", 0)),
                         output_tokens=int(usage.get("completion_tokens", 0)))


_SCORE = re.compile(r"^(?P<home>[A-Z][\w .'&-]+?)\s+(?P<hs>\d{1,3})\s*[-–]\s*(?P<as>\d{1,3})\s+"
                    r"(?P<away>[A-Z][\w .'&-]+?)$")


class MockLLM(LLMProvider):
    """Deterministic stand-in used in dev/tests. Builds output only from the supplied facts."""

    name = "mock"
    model = "mock-editorial-1"

    def generate_json(self, *, purpose, system, user, schema, context):
        if purpose == "extract":
            return LLMResult(self._extract(context), self.name, self.model, len(user) // 4, 50)
        if purpose == "generate":
            return LLMResult(self._generate(context), self.name, self.model, len(user) // 4, 200)
        raise LLMError(f"mock has no behaviour for {purpose}")

    def _extract(self, ctx):
        claims = []
        for item in ctx.get("items", []):
            head = item["headline"]
            text = re.sub(r"^(FT|Full time|Full-time)[:\s-]+", "", head, flags=re.I).rstrip(".")
            m = _SCORE.match(text)
            if m:
                claims.append({"fact_key": "result.score", "claim_type": "score",
                               "value_text": f"{m['home'].strip()} {m['hs']}-{m['as']} {m['away'].strip()}",
                               "evidence_item_ids": [item["id"]]})
            elif re.search(r"\b(sign|signs|signed|joins|transfer|bid|linked|move|loan)\b", head, re.I):
                claims.append({"fact_key": "transfer.report", "claim_type": "transfer", "value_text": head,
                               "evidence_item_ids": [item["id"]]})
            else:
                claims.append({"fact_key": "report.headline", "claim_type": "fact", "value_text": head,
                               "evidence_item_ids": [item["id"]]})
        return {"claims": claims}

    def _generate(self, ctx):
        claims = ctx["claims"]
        score = next((c for c in claims if c["claim_type"] == "score"), None)
        refs = [{"claim_id": c["claim_id"], "evidence_ids": c["evidence_ids"][:3]} for c in claims]
        label = ""
        if any(c.get("label") == "rumor" for c in claims):
            label = f"{ctx.get('rumor_label', 'RUMOUR')}: "
        if score and isinstance(score["value"], dict) and "home_score" in score["value"]:
            v = score["value"]
            h, a, hs, as_ = v["home"], v["away"], int(v["home_score"]), int(v["away_score"])
            if hs == as_:
                headline = f"{h} and {a} share the points"
                cap = {"x": f"FT: {h} {hs}–{as_} {a}.",
                       "instagram": f"Full time: {h} {hs}–{as_} {a}. Honours even.",
                       "facebook": f"{h} and {a} finish level at {hs}–{as_}."}
            else:
                w, l_, ws, ls = (h, a, hs, as_) if hs > as_ else (a, h, as_, hs)
                headline = f"{w} edge {l_}" if ws - ls == 1 else f"{w} beat {l_}"
                cap = {"x": f"FT: {h} {hs}–{as_} {a}.",
                       "instagram": f"Full time: {w} win {ws}–{ls}.",
                       "facebook": f"{w} finish with a {ws}–{ls} win over {l_}."}
        else:
            first = claims[0]
            text = first["value"].get("text") if isinstance(first["value"], dict) else str(first["value"])
            text = text or ctx.get("story_title", "Update")
            headline = text[:90]
            cap = {p: f"{label}{text}" for p in ("x", "instagram", "facebook")}
            label = ""
        variants = [{"platform": p, "caption": (label + cap[p])[:270], "alt_text": f"Graphic: {headline}"}
                    for p in ctx["platforms"]]
        return {"headline": label + headline, "category": ctx["category"], "claims": refs,
                "variants": variants, "warnings": []}


@lru_cache
def get_llm() -> LLMProvider:
    if settings.llm_provider == "anthropic":
        return AnthropicLLM()
    if settings.llm_provider == "openai":
        return OpenAILLM()
    return MockLLM()
