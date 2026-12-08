"""Group related source items into stories (exact keys first, then entities/time/similarity)."""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.domain.states import ItemStatus, StoryState
from app.ingest.normalize import jaccard, tokens
from app.models import SourceItem, Story, StoryItem
from app.models.base import utcnow

CATEGORY_BY_TYPE = {
    "match_result": "match_result", "result": "match_result", "fixture": "preview", "preview": "preview",
    "transfer": "transfer", "injury": "news", "news": "news", "comparison": "comparison",
}


def category_for(item_type: str) -> str:
    return CATEGORY_BY_TYPE.get(item_type.lower(), "news")


def _score(story: Story, story_heads: list[str], item: SourceItem) -> float:
    if item.event_key and story.event_key and item.event_key == story.event_key:
        return 1.0
    item_teams = set((item.entities or {}).get("teams", []))
    story_teams = set((story.entities or {}).get("teams", []))
    sim = max((jaccard(tokens(item.headline), tokens(h)) for h in story_heads), default=0.0)
    if item_teams and story_teams:
        overlap = len(item_teams & story_teams) / max(1, len(item_teams | story_teams))
        same_type = category_for(item.item_type) == story.category
        if overlap >= 0.99 and same_type:
            return 0.9
        if overlap > 0 and sim >= 0.3:
            return 0.5 + sim / 2
    return sim if sim >= 0.6 else 0.0


def cluster_item(db: Session, item: SourceItem) -> Story:
    window_start = utcnow() - timedelta(hours=settings.cluster_window_hours)
    q = select(Story).where(
        Story.created_at >= window_start,
        Story.state.notin_([StoryState.merged, StoryState.rejected]),
    )
    if item.sport_id:
        q = q.where((Story.sport_id == item.sport_id) | Story.sport_id.is_(None))
    best, best_score = None, 0.0
    for story in db.scalars(q):
        heads = list(db.scalars(
            select(SourceItem.headline).join(StoryItem, StoryItem.item_id == SourceItem.id)
            .where(StoryItem.story_id == story.id).limit(20)))
        s = _score(story, heads or [story.title], item)
        if s > best_score:
            best, best_score = story, s
    if best is None or best_score < 0.6:
        best = Story(
            title=item.headline, category=category_for(item.item_type), sport_id=item.sport_id,
            league_id=item.league_id, event_key=item.event_key, entities=dict(item.entities or {}),
            last_item_at=item.fetched_at,
        )
        db.add(best)
        db.flush()
    else:
        ents = dict(best.entities or {})
        for k, vals in (item.entities or {}).items():
            ents[k] = sorted(set(ents.get(k, [])) | set(vals))
        best.entities = ents
        best.last_item_at = item.fetched_at
        best.event_key = best.event_key or item.event_key
        if best.category == "news" and category_for(item.item_type) != "news":
            best.category = category_for(item.item_type)  # structured data refines a generic story
        best.version += 1
        if best.state == StoryState.verified:
            # later evidence can reopen a story for verification
            best.state = StoryState.researching
    db.add(StoryItem(story_id=best.id, item_id=item.id, method="auto"))
    item.status = ItemStatus.clustered
    return best
