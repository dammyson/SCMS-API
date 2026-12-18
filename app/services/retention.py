"""Retention: purge expired restricted source material and expire asset rights."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.states import AssetClearance, ItemStatus
from app.models import Asset, SourceItem
from app.models.base import utcnow


def purge_expired(db: Session) -> dict:
    now = utcnow()
    purged = 0
    for item in db.scalars(select(SourceItem).where(SourceItem.retention_until.isnot(None),
                                                    SourceItem.retention_until <= now,
                                                    SourceItem.status != ItemStatus.purged)):
        # keep the provenance skeleton (ids, hash, url) so evidence links still resolve
        item.excerpt = None
        item.meta = {"purged": True}
        item.status = ItemStatus.purged
        purged += 1
    expired = 0
    for asset in db.scalars(select(Asset).where(Asset.expires_at.isnot(None), Asset.expires_at <= now,
                                                Asset.clearance == AssetClearance.cleared)):
        asset.clearance = AssetClearance.expired  # no longer eligible for publishing
        expired += 1
    from app.services.x_discovery import purge_expired_posts

    return {"items_purged": purged, "assets_expired": expired, "x_posts_purged": purge_expired_posts(db)}
