"""Claim extraction and evidence-based verification.

* Structured licensed records produce typed claims deterministically.
* Unstructured items go through the LLM extractor, but only if their rights allow model input.
* Routine results/fixtures/stats are verified by an authoritative (tier 1) or licensed structured
  (tier 2) source. Material claims (transfers, injuries, quotes) need independent corroboration
  or become ``rumor`` awaiting a human decision. Conflicting values make a claim ``disputed``.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ai.llm import LLMError, get_llm
from app.ai.prompts import EXTRACT_PROMPT_VERSION, EXTRACT_SCHEMA, EXTRACT_SYSTEM, extract_user_prompt
from app.core.audit import audit
from app.core.security import canonical_json
from app.domain.states import STORY_TRANSITIONS, ClaimStatus, StoryState, check_transition
from app.models import AIRun, Claim, ClaimEvidence, Source, SourceItem, Story, StoryItem
from app.models.base import utcnow

ROUTINE_TYPES = {"score", "fixture", "stat"}
MATERIAL_TYPES = {"transfer", "injury", "quote"}


def _structured_claims(item: SourceItem) -> list[tuple[str, str, dict]]:
    """(fact_key, claim_type, value) from licensed structured metadata."""
    md, t = item.meta or {}, (item.item_type or "").lower()
    out: list[tuple[str, str, dict]] = []
    if t in ("match_result", "result") and {"home_team", "away_team", "home_score", "away_score"} <= md.keys():
        out.append(("result.score", "score", {
            "home": md["home_team"], "away": md["away_team"], "home_score": int(md["home_score"]),
            "away_score": int(md["away_score"]), "status": md.get("status", "FT"),
            "competition": md.get("competition")}))
    if t in ("fixture", "preview") and {"home_team", "away_team", "kickoff"} <= md.keys():
        out.append(("fixture.kickoff", "fixture", {
            "home": md["home_team"], "away": md["away_team"], "kickoff": md["kickoff"],
            "venue": md.get("venue"), "competition": md.get("competition")}))
    if t == "transfer" and {"player", "to_team"} <= md.keys():
        out.append(("transfer.move", "transfer", {
            "player": md["player"], "from": md.get("from_team"), "to": md["to_team"],
            "fee": md.get("fee"), "status": md.get("status", "reported")}))
    if t == "injury" and {"player", "status"} <= md.keys():
        out.append(("injury.status", "injury", {"player": md["player"], "team": md.get("team"),
                                                "status": md["status"], "expected_return": md.get("expected_return")}))
    for i, q in enumerate(md.get("quotes") or []):
        if q.get("speaker") and q.get("text"):
            key = "quote." + "".join(ch for ch in q["speaker"].lower() if ch.isalnum())[:40] + f".{i}"
            out.append((key, "quote", {"speaker": q["speaker"], "text": q["text"]}))
    for k, v in (md.get("stats") or {}).items():
        out.append((f"stat.{k}", "stat", {"name": k, "value": v}))
    return out


def _independence_group(item: SourceItem) -> str:
    return item.family_key


# Fields that define "the same fact" per type; descriptive extras (status, venue...) are ignored.
COMPARE_KEYS = {
    "score": ("home", "away", "home_score", "away_score"),
    "fixture": ("home", "away", "kickoff"),
    "transfer": ("player", "to"),
    "injury": ("player", "status"),
    "quote": ("speaker", "text"),
    "stat": ("name", "value"),
}


def _norm_value(v: dict, claim_type: str | None = None) -> str:
    keys = COMPARE_KEYS.get(claim_type or "")
    if keys and all(k in v for k in keys):
        v = {k: v[k] for k in keys}
    else:
        v = {k: val for k, val in v.items() if k not in ("competition", "venue", "status") and val is not None}
    v = {k: (" ".join(val.lower().split()) if isinstance(val, str) else val) for k, val in v.items()}
    return canonical_json(v)


def extract_claims(db: Session, story: Story, job_id: uuid.UUID | None = None) -> dict:
    rows = db.execute(
        select(SourceItem, Source).join(StoryItem, StoryItem.item_id == SourceItem.id)
        .join(Source, Source.id == SourceItem.source_id).where(StoryItem.story_id == story.id)
    ).all()
    found: dict[str, dict] = {}  # fact_key -> {"type", "evidence": [(item, source, value)]}
    unstructured: list[tuple[SourceItem, Source]] = []
    for item, source in rows:
        typed = _structured_claims(item)
        if typed:
            for fact_key, ctype, value in typed:
                found.setdefault(fact_key, {"type": ctype, "evidence": []})["evidence"].append((item, source, value))
        else:
            unstructured.append((item, source))

    llm_items = [(i, s) for i, s in unstructured if (i.rights or {}).get("allow_model_input")]
    ai_run = None
    if llm_items:
        llm = get_llm()
        payload = [{"id": str(i.id), "headline": i.headline, "excerpt": i.excerpt,
                    "published_at": i.source_published_at} for i, _ in llm_items]
        ai_run = AIRun(story_id=story.id, job_id=job_id, purpose="extract", provider=llm.name, model=llm.model,
                       prompt_version=EXTRACT_PROMPT_VERSION, input_evidence_ids=[p["id"] for p in payload],
                       started_at=utcnow())
        db.add(ai_run)
        try:
            res = llm.generate_json(purpose="extract", system=EXTRACT_SYSTEM, user=extract_user_prompt(payload),
                                    schema=EXTRACT_SCHEMA, context={"items": payload})
            ai_run.model, ai_run.input_tokens, ai_run.output_tokens = res.model, res.input_tokens, res.output_tokens
            ai_run.estimated_cost, ai_run.state = res.estimated_cost, "succeeded"
            by_id = {str(i.id): (i, s) for i, s in llm_items}
            for c in res.data.get("claims", []):
                ev = [by_id[e] for e in c.get("evidence_item_ids", []) if e in by_id]  # drop unknown ids
                if not ev or not c.get("fact_key"):
                    continue
                value = _parse_value(c["claim_type"], c["value_text"])
                slot = found.setdefault(c["fact_key"][:128], {"type": c["claim_type"], "evidence": []})
                for i, s in ev:
                    slot["evidence"].append((i, s, value))
        except LLMError as e:
            ai_run.state, ai_run.safe_error = "failed", e.code
        ai_run.ended_at = utcnow()

    existing = {c.fact_key: c for c in db.scalars(select(Claim).where(Claim.story_id == story.id))}
    created = 0
    for fact_key, slot in found.items():
        claim = existing.get(fact_key)
        if not claim:
            first_val = slot["evidence"][0][2]
            claim = Claim(story_id=story.id, fact_key=fact_key, claim_type=slot["type"], value_json=first_val)
            db.add(claim)
            db.flush()
            existing[fact_key] = claim
            created += 1
        have = {e.item_id for e in claim.evidence}
        for item, source, value in slot["evidence"]:
            if item.id in have:
                continue
            claim.evidence.append(ClaimEvidence(
                item_id=item.id, independence_group=_independence_group(item), value_json=value,
                source_tier=source.tier,
                excerpt_locator={"field": "metadata"} if item.meta else {"field": "headline"}))
            have.add(item.id)
            ts = item.source_published_at or item.fetched_at
            if ts and (claim.valid_at is None or ts > claim.valid_at):
                claim.valid_at = ts
    db.flush()
    return {"claims_created": created, "claims_total": len(existing), "ai_run_id": ai_run.id if ai_run else None}


def _parse_value(claim_type: str, text: str) -> dict:
    import re

    if claim_type == "score":
        m = re.match(r"^(.+?)\s+(\d+)\s*[-–]\s*(\d+)\s+(.+)$", text.strip())
        if m:
            return {"home": m[1].strip(), "away": m[4].strip(), "home_score": int(m[2]), "away_score": int(m[3])}
    return {"text": text.strip()}


def verify_claim(claim: Claim) -> None:
    """Apply evidence rules. Human decisions stick unless new contradicting evidence appears."""
    ev = claim.evidence
    if not ev:
        claim.status, claim.confidence = ClaimStatus.pending, 0.0
        return
    values = defaultdict(list)
    for e in ev:
        values[_norm_value(e.value_json, claim.claim_type)].append(e)
    conflict = len(values) > 1
    if conflict:
        majority = max(values.values(), key=len)
        for e in ev:
            e.contradicts = e not in majority
    claim.contradiction = conflict
    if conflict:
        claim.status = ClaimStatus.disputed
        claim.confidence = 0.2
        return
    if claim.decided_by:  # a reviewer already decided and nothing contradicts it
        return
    groups = {e.independence_group for e in ev}
    best_tier = min(e.source_tier for e in ev)
    independent = len(groups)
    claim.confidence = round(min(1.0, (0.6 if best_tier <= 2 else 0.3) + 0.15 * (independent - 1)), 2)
    value = claim.value_json or {}
    if claim.claim_type in ROUTINE_TYPES:
        claim.status = ClaimStatus.verified if (best_tier <= 2 or independent >= 2) else ClaimStatus.pending
    elif claim.claim_type in MATERIAL_TYPES:
        official = best_tier == 1 and value.get("status", "confirmed") in ("confirmed", "official", None)
        if official or independent >= 2:
            claim.status = ClaimStatus.verified
        else:
            claim.status, claim.label = ClaimStatus.rumor, "rumor"
    else:
        claim.status = ClaimStatus.verified if (best_tier == 1 or independent >= 2) else ClaimStatus.pending


def recompute_story_state(db: Session, story: Story, actor_id: uuid.UUID | None = None) -> str:
    claims = list(db.scalars(select(Claim).where(Claim.story_id == story.id)))
    if any(c.status == ClaimStatus.disputed for c in claims):
        target = StoryState.disputed
    elif any(c.status == ClaimStatus.verified for c in claims) and not any(
            c.status == ClaimStatus.pending and c.claim_type in MATERIAL_TYPES for c in claims):
        target = StoryState.verified
    else:
        target = StoryState.researching
    if story.state == StoryState.new:
        story.state = StoryState.researching
    if target != story.state:
        check_transition(STORY_TRANSITIONS, "story", story.state, target)
        audit(db, actor_id=actor_id, action="story.state_changed", entity_type="story", entity_id=story.id,
              summary={"from": story.state, "to": target})
        story.state = target
        story.version += 1
    story.is_developing = any(c.status in (ClaimStatus.rumor, ClaimStatus.pending) for c in claims)
    return story.state


def run_verification(db: Session, story_id: uuid.UUID, job_id: uuid.UUID | None = None,
                     actor_id: uuid.UUID | None = None) -> dict:
    story = db.get(Story, story_id)
    if not story or story.state in (StoryState.merged, StoryState.rejected):
        return {"skipped": True}
    if story.state != StoryState.researching:
        check_transition(STORY_TRANSITIONS, "story", story.state, StoryState.researching)
        story.state = StoryState.researching
    result = extract_claims(db, story, job_id)
    for claim in db.scalars(select(Claim).where(Claim.story_id == story.id)):
        verify_claim(claim)
    db.flush()
    state = recompute_story_state(db, story, actor_id)
    return {**result, "story_state": state}


def is_stale(claim: Claim, now: datetime | None = None) -> bool:
    """Outdated facts block approval: injuries/transfers go stale; fixtures go stale after kickoff."""
    now = now or utcnow()
    limits = {"injury": 3, "transfer": 7}
    if claim.claim_type in limits and claim.valid_at:
        return (now - claim.valid_at).days > limits[claim.claim_type]
    if claim.claim_type == "fixture":
        ko = (claim.value_json or {}).get("kickoff")
        try:
            return bool(ko) and datetime.fromisoformat(str(ko).replace("Z", "+00:00")) < now
        except ValueError:
            return False
    return False
