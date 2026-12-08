"""Editorial policy checks. Every blocking issue prevents submission, approval and publication.

Confidence scores are advisory and never substitute for evidence or human review.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.domain.states import AssetClearance, AssetStatus, ClaimStatus, StoryState
from app.ingest.normalize import clean_text
from app.models import Asset, Claim, Revision, SourceItem, Story, StoryItem, Variant
from app.models.base import utcnow
from app.services.verification import is_stale

PLATFORM_LIMITS = {
    "x": {"caption": 280, "max_media": 4, "media_required": False},
    "instagram": {"caption": 2200, "max_media": 1, "media_required": True},
    "facebook": {"caption": 63206, "max_media": 1, "media_required": False},
}
ALLOWED_MIME = {"image/png", "image/jpeg"}

PROHIBITED_PATTERNS = [
    re.compile(p, re.I) for p in (
        r"\bbreaking:?\s*(?:exclusive)?\s*sources say\b",  # unattributed sourcing
        r"\b(guaranteed|sure)\s+(win|bet|tip)s?\b",  # betting tips
        r"\b(odds|bet)\s+now\b",
        r"\beyewitness\b",
    )
]

_NUM = re.compile(r"(?<![\w#@])\d+(?:[.,]\d+)?")
_STRIP = re.compile(r"(https?://\S+|#\w+|@\w+)")
_QUOTED = re.compile(r"[\"“”]([^\"“”]{3,})[\"“”]")


@dataclass
class Issue:
    code: str
    message: str
    severity: str = "block"  # block|warn
    platform: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {k: v for k, v in self.__dict__.items() if v is not None}


@dataclass
class Report:
    issues: list[Issue] = field(default_factory=list)

    def add(self, *a, **kw):
        self.issues.append(Issue(*a, **kw))

    @property
    def ok(self) -> bool:
        return not any(i.severity == "block" for i in self.issues)

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "checked_at": utcnow().isoformat(), "issues": [i.as_dict() for i in self.issues]}


def _values_flat(obj: Any) -> list[str]:
    if isinstance(obj, dict):
        return [s for v in obj.values() for s in _values_flat(v)]
    if isinstance(obj, list):
        return [s for v in obj for s in _values_flat(v)]
    return [] if obj is None else [str(obj)]


def _numbers(text: str) -> set[str]:
    return {n.replace(",", ".") for n in _NUM.findall(_STRIP.sub(" ", text))}


def _shingles(text: str, n: int = 5) -> set[tuple[str, ...]]:
    words = re.findall(r"[a-z0-9]+", clean_text(text).lower())
    return {tuple(words[i:i + n]) for i in range(max(0, len(words) - n + 1))}


MIN_WORDS_FOR_SIMILARITY = 10


def source_similarity(text: str, sources: list[str]) -> float:
    """Share of the text's 5-word shingles that also appear in any source wording.

    Very short factual lines ("FT: A 2–1 B") are bare facts, not expression, and are not scored.
    """
    if len(re.findall(r"[a-z0-9]+", clean_text(text).lower())) < MIN_WORDS_FOR_SIMILARITY:
        return 0.0
    mine = _shingles(text)
    if not mine:
        return 0.0
    theirs: set[tuple[str, ...]] = set()
    for s in sources:
        theirs |= _shingles(s)
    return len(mine & theirs) / len(mine)


def check_asset(asset: Asset | None, platform: str | None, report: Report, asset_id: str) -> None:
    if asset is None:
        report.add("ASSET_MISSING", f"Asset {asset_id} does not exist.", platform=platform)
        return
    if asset.status != AssetStatus.ready:
        report.add("ASSET_NOT_READY", f"Asset {asset_id} is not finalized.", platform=platform)
    if asset.clearance != AssetClearance.cleared:
        report.add("ASSET_RIGHTS", f"Asset {asset_id} is not rights-cleared ({asset.clearance}).", platform=platform)
    if asset.expires_at and asset.expires_at <= utcnow():
        report.add("ASSET_EXPIRED", f"Asset {asset_id} rights expired.", platform=platform)
    scope = asset.rights_scope or {}
    if asset.kind == "upload" and not scope.get("commercial", False):
        report.add("ASSET_RIGHTS", f"Asset {asset_id} has no commercial-use right.", platform=platform)
    if platform and scope.get("platforms") and platform not in scope["platforms"]:
        report.add("ASSET_RIGHTS", f"Asset {asset_id} is not licensed for {platform}.", platform=platform)
    if asset.mime not in ALLOWED_MIME:
        report.add("ASSET_FORMAT", f"Asset {asset_id} has unsupported type {asset.mime}.", platform=platform)


def validate_revision(db: Session, revision: Revision, *, for_publish: bool = False) -> Report:
    report = Report()
    draft = revision.draft
    story = db.get(Story, draft.story_id)
    if story is None or story.state in (StoryState.rejected, StoryState.merged):
        report.add("STORY_STATE", f"Story is {story.state if story else 'missing'}.")
    elif story.state == StoryState.disputed:
        report.add("STORY_DISPUTED", "Story has conflicting sources; resolve disputed claims first.")

    claims = {str(c.id): c for c in db.scalars(select(Claim).where(Claim.story_id == draft.story_id))}
    refs = revision.claim_refs or []
    if not refs:
        report.add("NO_CLAIMS", "Revision must reference at least one evidenced claim.")
    used: list[Claim] = []
    for ref in refs:
        c = claims.get(str(ref.get("claim_id")))
        if not c:
            report.add("CLAIM_MISSING", f"Claim {ref.get('claim_id')} is not part of this story.")
            continue
        used.append(c)
        ev_ids = {str(e.id) for e in c.evidence}
        if not ref.get("evidence_ids"):
            report.add("EVIDENCE_MISSING", f"Claim {c.fact_key} has no evidence reference.")
        for eid in ref.get("evidence_ids") or []:
            if str(eid) not in ev_ids:
                report.add("EVIDENCE_MISMATCH", f"Evidence {eid} does not support claim {c.fact_key}.")
        if c.status == ClaimStatus.disputed or c.contradiction:
            report.add("CLAIM_DISPUTED", f"Claim {c.fact_key} has conflicting sources.")
        elif c.status == ClaimStatus.rumor:
            if not (c.decided_by and c.label == "rumor"):
                report.add("RUMOR_UNDECIDED", f"Rumour {c.fact_key} needs an editor decision and rumour label.")
        elif c.status != ClaimStatus.verified:
            report.add("CLAIM_UNSUPPORTED", f"Claim {c.fact_key} is {c.status}, not verified.")
        if is_stale(c):
            report.add("STALE_CLAIM", f"Claim {c.fact_key} is outdated.")

    allowed_numbers = {n for c in used for v in _values_flat(c.value_json) for n in _numbers(v)}
    quote_texts = [" ".join(str(c.value_json.get("text", "")).lower().split())
                   for c in used if c.claim_type == "quote"]
    has_rumor = any(c.status == ClaimStatus.rumor for c in used)

    source_texts = [h for row in db.execute(
        select(SourceItem.headline, SourceItem.excerpt).join(StoryItem, StoryItem.item_id == SourceItem.id)
        .where(StoryItem.story_id == draft.story_id)).all() for h in row if h]

    from app.models import BrandSettings

    brand = db.scalar(select(BrandSettings).limit(1))
    rumor_label = (brand.rumor_label if brand else "RUMOUR").lower()

    texts: list[tuple[str | None, str]] = [(None, revision.headline)] + [(v.platform, v.caption)
                                                                         for v in revision.variants]
    for platform, text in texts:
        extra = _numbers(text) - allowed_numbers
        if extra:
            report.add("NUMBER_UNSUPPORTED", f"Numbers {sorted(extra)} are not backed by a claim.", platform=platform)
        for q in _QUOTED.findall(text):
            qn = " ".join(q.lower().split())
            if not any(qn in t for t in quote_texts):
                report.add("QUOTE_UNSUPPORTED", "Quoted text does not match an evidenced quote.", platform=platform)
        sim = source_similarity(text, source_texts)
        if sim >= settings.similarity_block_threshold:
            report.add("SOURCE_SIMILARITY", f"Text reuses source wording ({sim:.0%} overlap).", platform=platform)
        for pat in PROHIBITED_PATTERNS:
            if pat.search(text):
                report.add("PROHIBITED_CONTENT", f"Prohibited phrasing: '{pat.pattern}'.", platform=platform)
        if has_rumor and platform and rumor_label not in text.lower() and "rumour" not in text.lower() \
                and "rumor" not in text.lower():
            report.add("RUMOR_LABEL_MISSING", "Rumour content must be visibly labelled.", platform=platform)

    if not revision.variants:
        report.add("NO_VARIANTS", "Revision has no platform variants.")
    for v in revision.variants:
        _check_variant(db, v, report)
    return report


def _check_variant(db: Session, v: Variant, report: Report) -> None:
    lim = PLATFORM_LIMITS.get(v.platform)
    if lim is None:
        report.add("PLATFORM_UNSUPPORTED", f"Platform {v.platform} is not supported.", platform=v.platform)
        return
    if not v.caption.strip():
        report.add("CAPTION_EMPTY", "Caption is empty.", platform=v.platform)
    if len(v.caption) > lim["caption"]:
        report.add("LENGTH_EXCEEDED", f"Caption is {len(v.caption)} chars (max {lim['caption']}).",
                   platform=v.platform)
    media = v.media_asset_ids or []
    if lim["media_required"] and not media:
        report.add("MEDIA_REQUIRED", f"{v.platform} posts need an image.", platform=v.platform)
    if len(media) > lim["max_media"]:
        report.add("MEDIA_COUNT", f"At most {lim['max_media']} image(s) for {v.platform}.", platform=v.platform)
    if media and not (v.alt_text or "").strip():
        report.add("ALT_TEXT_MISSING", "Images should have alt text.", severity="warn", platform=v.platform)
    for aid in media:
        try:
            asset = db.get(Asset, uuid.UUID(str(aid)))
        except ValueError:
            asset = None
        check_asset(asset, v.platform, report, str(aid))
