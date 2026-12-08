"""Roles and permissions. Authorization is always checked server-side."""

from __future__ import annotations

from enum import StrEnum


class P(StrEnum):
    dashboard_read = "dashboard:read"
    sources_read = "sources:read"
    sources_write = "sources:write"
    items_submit = "items:submit"
    stories_read = "stories:read"
    stories_write = "stories:write"
    claims_review = "claims:review"
    drafts_write = "drafts:write"
    revisions_submit = "revisions:submit"
    approvals_read = "approvals:read"
    approvals_decide = "approvals:decide"
    publish_read = "publish:read"
    publish_write = "publish:write"
    publish_reconcile = "publish:reconcile"
    corrections_write = "corrections:write"
    accounts_read = "accounts:read"
    accounts_manage = "accounts:manage"
    templates_write = "templates:write"
    assets_read = "assets:read"
    assets_write = "assets:write"
    analytics_read = "analytics:read"
    automation_manage = "automation:manage"
    publishing_pause = "publishing:pause"
    users_manage = "users:manage"
    audit_read = "audit:read"
    brand_write = "brand:write"
    catalog_write = "catalog:write"


READ_ONLY = {
    P.dashboard_read, P.sources_read, P.stories_read, P.approvals_read, P.publish_read,
    P.accounts_read, P.assets_read, P.analytics_read,
}

ROLE_PERMISSIONS: dict[str, set[str]] = {
    "admin": {p.value for p in P},
    "editor": READ_ONLY | {
        P.items_submit, P.stories_write, P.claims_review, P.drafts_write, P.revisions_submit,
        P.assets_write, P.corrections_write,
    },
    "reviewer": READ_ONLY | {P.approvals_decide, P.claims_review},
    "publisher": READ_ONLY | {P.publish_write, P.publish_reconcile, P.publishing_pause},
    "viewer": set(READ_ONLY),
}

ROLE_DESCRIPTIONS = {
    "admin": "Full access including users, accounts, automation and emergency pause.",
    "editor": "Builds stories, verifies claims, writes drafts and submits revisions.",
    "reviewer": "Approves or rejects exact revisions; reviews claims.",
    "publisher": "Schedules, cancels, retries and reconciles deliveries.",
    "viewer": "Read-only.",
}
