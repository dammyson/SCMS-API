"""Enumerations and server-enforced state machines (spec A07)."""

from __future__ import annotations

from enum import StrEnum


class UserStatus(StrEnum):
    invited = "invited"
    active = "active"
    disabled = "disabled"


class SourceKind(StrEnum):
    rss = "rss"
    licensed_api = "licensed_api"
    manual = "manual"
    x = "x"  # a monitored X account, collected by X discovery (not the generic source sync)


class ItemStatus(StrEnum):
    new = "new"
    clustered = "clustered"
    ignored = "ignored"
    purged = "purged"


class StoryState(StrEnum):
    new = "new"
    researching = "researching"
    verified = "verified"
    disputed = "disputed"
    rejected = "rejected"
    merged = "merged"


class ClaimStatus(StrEnum):
    pending = "pending"
    verified = "verified"
    disputed = "disputed"
    rumor = "rumor"  # needs explicit rumor label + human decision
    rejected = "rejected"


class RevisionState(StrEnum):
    draft = "draft"
    in_review = "in_review"
    approved = "approved"
    changes_requested = "changes_requested"
    rejected = "rejected"
    superseded = "superseded"


class Decision(StrEnum):
    approve = "approve"
    reject = "reject"
    request_changes = "request_changes"


class DeliveryState(StrEnum):
    scheduled = "scheduled"
    queued = "queued"
    publishing = "publishing"
    published = "published"
    retry_wait = "retry_wait"
    failed = "failed"
    unknown = "unknown"
    cancelled = "cancelled"


class AttemptOutcome(StrEnum):
    pending = "pending"
    success = "success"
    transient_error = "transient_error"
    permanent_error = "permanent_error"
    auth_error = "auth_error"
    unknown = "unknown"


class AccountStatus(StrEnum):
    active = "active"
    paused = "paused"
    auth_error = "auth_error"
    disconnected = "disconnected"


class Platform(StrEnum):
    x = "x"
    instagram = "instagram"
    facebook = "facebook"


class AssetClearance(StrEnum):
    pending = "pending"
    cleared = "cleared"
    rejected = "rejected"
    expired = "expired"


class AssetStatus(StrEnum):
    pending_upload = "pending_upload"
    ready = "ready"
    quarantined = "quarantined"


class JobState(StrEnum):
    queued = "queued"
    running = "running"
    succeeded = "succeeded"
    failed = "failed"


class AutomationMode(StrEnum):
    off = "off"
    suggest = "suggest"
    auto_draft = "auto_draft"
    auto_publish = "auto_publish"  # Phase 2 only, after owner sign-off


STORY_TRANSITIONS: dict[str, set[str]] = {
    StoryState.new: {StoryState.researching, StoryState.rejected, StoryState.merged},
    StoryState.researching: {
        StoryState.verified,
        StoryState.disputed,
        StoryState.rejected,
        StoryState.merged,
    },
    # later evidence can reopen
    StoryState.verified: {StoryState.researching, StoryState.disputed, StoryState.rejected, StoryState.merged},
    StoryState.disputed: {StoryState.researching, StoryState.verified, StoryState.rejected, StoryState.merged},
    StoryState.rejected: {StoryState.researching},
    StoryState.merged: set(),
}

REVISION_TRANSITIONS: dict[str, set[str]] = {
    RevisionState.draft: {RevisionState.in_review, RevisionState.superseded},
    RevisionState.in_review: {
        RevisionState.approved,
        RevisionState.changes_requested,
        RevisionState.rejected,
        RevisionState.superseded,
    },
    RevisionState.approved: {RevisionState.superseded},
    RevisionState.changes_requested: {RevisionState.superseded},
    RevisionState.rejected: {RevisionState.superseded},
    RevisionState.superseded: set(),
}

DELIVERY_TRANSITIONS: dict[str, set[str]] = {
    DeliveryState.scheduled: {DeliveryState.queued, DeliveryState.cancelled},
    DeliveryState.queued: {DeliveryState.publishing, DeliveryState.scheduled, DeliveryState.cancelled},
    DeliveryState.publishing: {
        DeliveryState.published,
        DeliveryState.retry_wait,
        DeliveryState.failed,
        DeliveryState.unknown,
        DeliveryState.scheduled,  # preflight deferral (pause) before any request was sent
    },
    DeliveryState.retry_wait: {DeliveryState.queued, DeliveryState.cancelled},
    DeliveryState.failed: {DeliveryState.queued},  # explicit operator retry of a known failure
    DeliveryState.unknown: {DeliveryState.published, DeliveryState.failed},  # via reconcile only
    DeliveryState.published: set(),
    DeliveryState.cancelled: set(),
}

UNSENT_DELIVERY_STATES = {DeliveryState.scheduled, DeliveryState.queued, DeliveryState.retry_wait}


class InvalidTransition(Exception):
    def __init__(self, entity: str, current: str, target: str):
        self.entity, self.current, self.target = entity, current, target
        super().__init__(f"{entity} cannot move from {current} to {target}")


def check_transition(table: dict[str, set[str]], entity: str, current: str, target: str) -> None:
    if target not in table.get(current, set()):
        raise InvalidTransition(entity, current, target)
