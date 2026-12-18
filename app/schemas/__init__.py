"""Request/response schemas (OpenAPI is generated from these)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any, Generic, Literal, TypeVar

from pydantic import AfterValidator, BaseModel, ConfigDict, EmailStr, Field, field_validator

T = TypeVar("T")

PlatformName = Literal["x", "instagram", "facebook"]


class ORM(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class Page(BaseModel, Generic[T]):
    items: list[T]
    next_cursor: str | None = None


class JobAccepted(BaseModel):
    job_id: uuid.UUID
    state: str = "queued"


# --- auth / users ---------------------------------------------------------------------------

class LoginIn(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=200)


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int


class AcceptInviteIn(BaseModel):
    token: str = Field(min_length=10, max_length=200)
    password: str = Field(min_length=12, max_length=200)
    name: str | None = Field(default=None, max_length=200)


class InvitePreviewOut(BaseModel):
    email: str
    name: str
    roles: list[str]
    expires_at: datetime
    invited_by: str | None = None


class UserOut(ORM):
    id: uuid.UUID
    email: str
    name: str
    status: str
    roles: list[str] = []
    created_at: datetime
    last_login_at: datetime | None = None
    version: int = 1  # send back as expected_version when changing the user

    @field_validator("roles", mode="before")
    @classmethod
    def _roles(cls, v):
        return [r.name if hasattr(r, "name") else r for r in v or []]


class MeOut(UserOut):
    permissions: list[str]
    env: str
    publish_mode: str


class InviteIn(BaseModel):
    email: EmailStr
    name: str = Field(default="", max_length=200)
    roles: list[str] = Field(min_length=1)


class InviteOut(BaseModel):
    user: UserOut
    invite_token: str
    expires_at: datetime
    note: str = "Deliver this one-time token to the invitee out of band; it is not shown again."


class UserPatch(BaseModel):
    expected_version: int
    name: str | None = None
    status: Literal["active", "disabled"] | None = None
    roles: list[str] | None = None
    extra_permissions: list[str] | None = None


# --- catalog ---------------------------------------------------------------------------------

class SportOut(ORM):
    id: uuid.UUID
    slug: str
    name: str


class LeagueOut(ORM):
    id: uuid.UUID
    sport_id: uuid.UUID
    slug: str
    name: str
    aliases: list = []


def _clean_aliases(v: list[str]) -> list[str]:
    """Trim, collapse spaces and drop duplicates (case-insensitive)."""
    seen, out = set(), []
    for a in v:
        a = " ".join(str(a).split())[:128]
        if a and a.lower() not in seen:
            seen.add(a.lower())
            out.append(a)
    return out


Aliases = Annotated[list[str], AfterValidator(_clean_aliases)]


class LeagueIn(BaseModel):
    sport_id: uuid.UUID
    name: str = Field(min_length=1, max_length=128)
    aliases: Aliases = []



class LeaguePatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    aliases: Aliases | None = None



class TeamOut(ORM):
    id: uuid.UUID
    sport_id: uuid.UUID
    league_id: uuid.UUID | None
    name: str
    short_name: str | None
    aliases: list


class TeamIn(BaseModel):
    sport_id: uuid.UUID
    league_id: uuid.UUID | None = None
    name: str = Field(min_length=1, max_length=128)
    short_name: str | None = Field(default=None, max_length=32)
    aliases: Aliases = []



class TeamPatch(BaseModel):
    league_id: uuid.UUID | None = None
    name: str | None = Field(default=None, min_length=1, max_length=128)
    short_name: str | None = Field(default=None, max_length=32)
    aliases: Aliases | None = None



class PlayerOut(ORM):
    id: uuid.UUID
    sport_id: uuid.UUID
    team_id: uuid.UUID | None
    name: str
    aliases: list


class PlayerIn(BaseModel):
    sport_id: uuid.UUID
    team_id: uuid.UUID | None = None
    name: str = Field(min_length=1, max_length=128)
    aliases: Aliases = []



class PlayerPatch(BaseModel):
    team_id: uuid.UUID | None = None
    name: str | None = Field(default=None, min_length=1, max_length=128)
    aliases: Aliases | None = None



# --- sources ----------------------------------------------------------------------------------

class RightsPolicy(BaseModel):
    store_excerpt: bool = False
    max_excerpt_chars: int = Field(default=280, ge=0, le=1000)
    allow_model_input: bool = False
    commercial_use: bool = False
    retention_days: int | None = Field(default=None, ge=1, le=3650)
    attribution: str | None = Field(default=None, max_length=200)
    license: str = Field(default="unspecified", max_length=100)


class SourceIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    kind: Literal["rss", "licensed_api", "manual"]
    endpoint: str | None = Field(default=None, max_length=2000)
    sport_id: uuid.UUID | None = None
    tier: int = Field(default=3, ge=1, le=4)
    poll_seconds: int = Field(default=300, ge=60, le=86400)
    enabled: bool = True
    rights_policy: RightsPolicy = RightsPolicy()
    allowed_hosts: list[str] = []
    secret_ref: str | None = None


class SourcePatch(BaseModel):
    expected_version: int
    name: str | None = Field(default=None, max_length=200)
    enabled: bool | None = None
    poll_seconds: int | None = Field(default=None, ge=60, le=86400)
    tier: int | None = Field(default=None, ge=1, le=4)
    rights_policy: RightsPolicy | None = None
    allowed_hosts: list[str] | None = None
    secret_ref: str | None = None


class SourceOut(ORM):
    id: uuid.UUID
    name: str
    kind: str
    endpoint: str | None
    sport_id: uuid.UUID | None
    tier: int
    poll_seconds: int
    enabled: bool
    rights_policy: dict
    allowed_hosts: list
    has_secret: bool = False
    last_synced_at: datetime | None
    last_error: str | None
    version: int
    created_at: datetime


class SourceItemOut(ORM):
    id: uuid.UUID
    source_id: uuid.UUID
    external_id: str | None
    canonical_url: str | None
    headline: str
    excerpt: str | None
    item_type: str
    status: str
    sport_id: uuid.UUID | None
    event_key: str | None
    entities: dict
    meta: dict = Field(serialization_alias="metadata")
    rights: dict
    source_published_at: datetime | None
    fetched_at: datetime
    retention_until: datetime | None
    created_at: datetime
    story_id: uuid.UUID | None = None  # the active (unmerged) story this item belongs to, if any


class ManualItemIn(BaseModel):
    source_id: uuid.UUID
    url: str = Field(max_length=2000)
    headline: str = Field(min_length=3, max_length=500)
    note: str | None = Field(default=None, max_length=1000)
    item_type: str = "news"


# --- stories / claims ---------------------------------------------------------------------------

class StoryIn(BaseModel):
    title: str = Field(min_length=3, max_length=300)
    source_item_ids: list[uuid.UUID] = Field(min_length=1)
    category: str = "news"
    sport_id: uuid.UUID | None = None


class StoryPatch(BaseModel):
    expected_version: int
    title: str | None = Field(default=None, max_length=300)
    category: str | None = None
    priority: int | None = Field(default=None, ge=-10, le=10)
    assignee_id: uuid.UUID | None = None
    state: Literal["researching", "rejected"] | None = None
    reason: str | None = None


class StoryOut(ORM):
    id: uuid.UUID
    title: str
    category: str
    sport_id: uuid.UUID | None
    league_id: uuid.UUID | None
    event_key: str | None
    state: str
    priority: int
    assignee_id: uuid.UUID | None
    entities: dict
    is_developing: bool
    merged_into_id: uuid.UUID | None
    version: int
    created_at: datetime
    updated_at: datetime


class EvidenceOut(ORM):
    id: uuid.UUID
    item_id: uuid.UUID
    excerpt_locator: dict
    independence_group: str
    value_json: dict
    contradicts: bool
    source_tier: int


class ClaimOut(ORM):
    id: uuid.UUID
    fact_key: str
    claim_type: str
    value_json: dict
    status: str
    confidence: float
    valid_at: datetime | None
    contradiction: bool
    label: str | None
    decided_by: uuid.UUID | None
    decision_reason: str | None
    version: int
    evidence: list[EvidenceOut]


class StoryDetail(StoryOut):
    items: list[SourceItemOut]
    claims: list[ClaimOut]
    drafts: list[uuid.UUID]


class ClaimPatch(BaseModel):
    expected_version: int
    status: Literal["verified", "rumor", "rejected", "disputed", "pending"]
    reason: str = Field(min_length=3, max_length=1000)
    label: Literal["rumor", "developing"] | None = None
    evidence_ids: list[uuid.UUID] = []
    value_json: dict | None = None


class MergeIn(BaseModel):
    target_story_id: uuid.UUID
    reason: str | None = None


class RoundupIn(BaseModel):
    """Games to collect into one roundup post (each needs a verified score or fixture)."""
    story_ids: list[uuid.UUID] = Field(min_length=2, max_length=12)
    title: str | None = Field(default=None, max_length=200)


class SplitIn(BaseModel):
    item_ids: list[uuid.UUID] = Field(min_length=1)
    title: str | None = None
    reason: str | None = None


# --- drafts / revisions -----------------------------------------------------------------------------

class DraftIn(BaseModel):
    category: str = "news"
    language: str = Field(default="en", max_length=8)
    platforms: list[PlatformName] = Field(min_length=1)
    template_id: uuid.UUID | None = None


class DraftCreated(BaseModel):
    draft_id: uuid.UUID
    job_id: uuid.UUID


class VariantIn(BaseModel):
    platform: PlatformName
    caption: str = Field(min_length=1, max_length=63206)
    media_asset_ids: list[uuid.UUID] = []
    alt_text: str | None = Field(default=None, max_length=1000)
    attribution: str | None = Field(default=None, max_length=300)


class ClaimRefIn(BaseModel):
    claim_id: uuid.UUID
    evidence_ids: list[uuid.UUID] = Field(min_length=1)


class RevisionIn(BaseModel):
    expected_version: int
    headline: str = Field(min_length=3, max_length=200)
    body: str | None = Field(default=None, max_length=5000)
    labels: list[Literal["rumor", "developing", "opinion"]] = []
    claim_refs: list[ClaimRefIn] = Field(min_length=1)
    variants: list[VariantIn] = Field(min_length=1)


class VariantOut(ORM):
    id: uuid.UUID
    platform: str
    caption: str
    media_asset_ids: list
    alt_text: str | None
    attribution: str | None
    template_version_id: uuid.UUID | None


class RevisionOut(ORM):
    id: uuid.UUID
    draft_id: uuid.UUID
    number: int
    state: str
    headline: str
    body: str | None
    labels: list
    claim_refs: list
    generated: bool
    model: str | None
    prompt_version: str | None
    validation: dict
    content_hash: str | None
    author_id: uuid.UUID | None
    submitted_at: datetime | None
    superseded_by_id: uuid.UUID | None
    created_at: datetime
    variants: list[VariantOut]


class DraftOut(ORM):
    id: uuid.UUID
    story_id: uuid.UUID
    category: str
    language: str
    platforms: list
    template_id: uuid.UUID | None
    author_id: uuid.UUID | None
    version: int
    created_at: datetime
    revisions: list[RevisionOut]


class DraftSummary(BaseModel):
    id: uuid.UUID
    story_id: uuid.UUID
    category: str
    platforms: list
    author_id: uuid.UUID | None
    version: int
    created_at: datetime
    updated_at: datetime
    latest_revision: RevisionOut | None = None


class RenderIn(BaseModel):
    template_version_id: uuid.UUID
    fields: dict[str, Any]
    asset_ids: list[uuid.UUID] = []
    ratios: list[str] | None = None


class RegenerateIn(BaseModel):
    field: str = Field(pattern=r"^(headline|caption:(x|instagram|facebook))$")
    expected_version: int | None = None


class StudioCardIn(BaseModel):
    """The card designed in Studio, captured in the browser: one PNG per ratio (base64 or data: URL)."""

    template_version_id: uuid.UUID
    fields: dict[str, Any] = {}
    asset_ids: list[uuid.UUID] = []
    images: dict[str, str]


class StudioCardOut(BaseModel):
    assets: dict[str, str]
    attached_to_revision: bool


class DecisionIn(BaseModel):
    decision: Literal["approve", "reject", "request_changes"]
    reason: str | None = Field(default=None, max_length=2000)
    expected_content_hash: str | None = None


class ApprovalOut(ORM):
    id: uuid.UUID
    revision_id: uuid.UUID
    approver_id: uuid.UUID
    decision: str
    reason: str | None
    reviewed_at: datetime
    approved_content_hash: str | None


class ReviewItem(BaseModel):
    revision: RevisionOut
    story_id: uuid.UUID
    story_title: str
    approvals: list[ApprovalOut]


# --- jobs -----------------------------------------------------------------------------------------

class BackgroundJobOut(ORM):
    id: uuid.UUID
    kind: str
    state: str
    entity_type: str | None
    entity_id: uuid.UUID | None
    result: dict
    safe_error: str | None
    created_at: datetime
    started_at: datetime | None
    ended_at: datetime | None


# --- publishing -------------------------------------------------------------------------------------

class PublishJobsIn(BaseModel):
    revision_id: uuid.UUID
    account_ids: list[uuid.UUID] = Field(min_length=1)
    scheduled_at: datetime | None = None
    correction_id: uuid.UUID | None = None


class AttemptOut(ORM):
    id: uuid.UUID
    attempt_no: int
    provider_request_id: str | None
    remote_container_id: str | None
    remote_media_ids: list
    started_at: datetime
    ended_at: datetime | None
    outcome: str
    http_status: int | None
    safe_error: str | None
    duration_ms: int | None


class PublishJobOut(ORM):
    id: uuid.UUID
    revision_id: uuid.UUID
    variant_id: uuid.UUID
    account_id: uuid.UUID
    platform: str
    kind: str
    correction_id: uuid.UUID | None
    scheduled_at: datetime
    state: str
    attempt_count: int
    next_attempt_at: datetime | None
    remote_post_id: str | None
    remote_url: str | None
    error_code: str | None
    safe_error: str | None
    published_at: datetime | None
    version: int
    created_at: datetime


class PublishJobDetail(PublishJobOut):
    attempts: list[AttemptOut]


class PublishJobPatch(BaseModel):
    expected_version: int
    scheduled_at: datetime


class ReasonIn(BaseModel):
    reason: str | None = Field(default=None, max_length=1000)


class RequiredReasonIn(BaseModel):
    reason: str = Field(min_length=3, max_length=1000)


class ReconcileIn(BaseModel):
    outcome: Literal["published", "failed"] | None = None
    remote_post_id: str | None = Field(default=None, max_length=128)
    remote_url: str | None = Field(default=None, max_length=2000)
    note: str | None = Field(default=None, max_length=1000)


class CorrectionIn(BaseModel):
    prior_job_ids: list[uuid.UUID] = Field(min_length=1)
    corrected_revision_id: uuid.UUID
    reason: str = Field(min_length=3, max_length=2000)
    action: Literal["new_post", "reply"] = "new_post"


class CorrectionOut(ORM):
    id: uuid.UUID
    story_id: uuid.UUID
    old_revision_id: uuid.UUID | None
    old_job_ids: list
    corrected_revision_id: uuid.UUID
    reason: str
    action: str
    state: str
    outcome: str | None
    remote_ids: list
    actor_id: uuid.UUID
    created_at: datetime


# --- accounts ----------------------------------------------------------------------------------------

class SocialAccountOut(ORM):
    id: uuid.UUID
    platform: str
    external_account_id: str
    display_name: str
    env: str
    status: str
    granted_scopes: list
    expires_at: datetime | None
    last_error: str | None
    last_health_check_at: datetime | None = None
    auto_refresh: bool = False
    profile: dict = {}
    version: int
    created_at: datetime


class AccountVerifyOut(BaseModel):
    ok: bool
    checked: bool  # False: the provider has no read-only check (mock)
    refreshed: bool
    identity: str | None
    error_code: str | None
    message: str | None
    account: SocialAccountOut


class ConnectOut(BaseModel):
    authorize_url: str
    expires_at: datetime


# --- templates / assets ---------------------------------------------------------------------------------

class TemplateIn(BaseModel):
    slug: str = Field(pattern=r"^[a-z0-9_]{3,64}$")
    name: str = Field(max_length=128)
    category: str
    field_schema: dict
    render_config: dict


class TemplateVersionOut(ORM):
    id: uuid.UUID
    version: int
    field_schema: dict
    render_config: dict
    created_at: datetime


class TemplateOut(ORM):
    id: uuid.UUID
    slug: str
    name: str
    category: str
    latest_version: int
    versions: list[TemplateVersionOut]


class AssetIn(BaseModel):
    mime: Literal["image/png", "image/jpeg"]
    size_bytes: int = Field(gt=0)
    filename: str | None = Field(default=None, max_length=200)
    alt_text: str | None = Field(default=None, max_length=1000)
    credit: str | None = Field(default=None, max_length=300)
    kind: Literal["upload", "logo"] = "upload"
    rights_scope: dict = Field(default_factory=dict)
    expires_at: datetime | None = None


class AssetOut(ORM):
    id: uuid.UUID
    kind: str
    mime: str
    size_bytes: int | None
    width: int | None
    height: int | None
    hash: str | None
    status: str
    clearance: str
    rights_scope: dict
    expires_at: datetime | None
    alt_text: str | None
    credit: str | None
    provenance: dict
    created_at: datetime
    version: int = 1
    preview_url: str | None = None  # short-lived signed link (lists only)


class AssetCreated(BaseModel):
    asset: AssetOut
    upload_url: str
    upload_method: str = "PUT"
    upload_headers: dict[str, str]


class AssetPatch(BaseModel):
    expected_version: int
    alt_text: str | None = Field(default=None, max_length=1000)
    credit: str | None = Field(default=None, max_length=300)
    rights_scope: dict | None = None
    expires_at: datetime | None = None
    clearance: Literal["cleared", "pending", "rejected"] | None = None


class AssetFinalizeIn(BaseModel):
    clearance: Literal["cleared", "pending", "rejected"] = "cleared"


# --- admin ---------------------------------------------------------------------------------------

class AutomationRuleIn(BaseModel):
    name: str = Field(max_length=128)
    category: str
    sport_id: uuid.UUID | None = None
    allowed_source_ids: list[uuid.UUID] = []
    mode: Literal["off", "suggest", "auto_draft", "auto_publish"] = "off"
    thresholds: dict = {}
    quotas: dict = {}
    platforms: list[PlatformName] = []
    enabled: bool = False
    effective_at: datetime | None = None


class AutomationRulePatch(BaseModel):
    expected_version: int
    name: str | None = None
    mode: Literal["off", "suggest", "auto_draft", "auto_publish"] | None = None
    thresholds: dict | None = None
    quotas: dict | None = None
    platforms: list[PlatformName] | None = None
    allowed_source_ids: list[uuid.UUID] | None = None
    enabled: bool | None = None
    effective_at: datetime | None = None


class AutopostIn(BaseModel):
    enabled: bool
    reason: str | None = Field(default=None, max_length=500)


class AutomationRuleOut(ORM):
    id: uuid.UUID
    name: str
    category: str
    sport_id: uuid.UUID | None
    allowed_source_ids: list
    mode: str
    thresholds: dict
    quotas: dict
    platforms: list
    enabled: bool
    version: int
    effective_at: datetime | None
    created_at: datetime


class AuditEventOut(ORM):
    id: uuid.UUID
    actor_id: uuid.UUID | None
    actor_type: str
    action: str
    entity_type: str
    entity_id: uuid.UUID | None
    summary: dict
    correlation_id: str | None
    created_at: datetime


class BrandOut(ORM):
    id: uuid.UUID
    name: str
    handle: str | None
    colors: dict
    font_family: str
    logo_asset_id: uuid.UUID | None
    default_hashtags: dict
    attribution_format: str
    rumor_label: str
    developing_label: str
    version: int


class BrandPatch(BaseModel):
    expected_version: int
    name: str | None = Field(default=None, max_length=128)
    handle: str | None = Field(default=None, max_length=64)
    colors: dict[str, str] | None = None
    font_family: str | None = Field(default=None, max_length=64)
    logo_asset_id: uuid.UUID | None = None
    default_hashtags: dict | None = None
    attribution_format: str | None = None
    rumor_label: str | None = Field(default=None, max_length=32)
    developing_label: str | None = Field(default=None, max_length=32)

    @field_validator("colors")
    @classmethod
    def _hex(cls, v):
        import re

        for k, c in (v or {}).items():
            if not re.fullmatch(r"#[0-9A-Fa-f]{6}", c):
                raise ValueError(f"color {k} must be #RRGGBB")
        return v


# --- X discovery ----------------------------------------------------------------------------------

class XAccountIn(BaseModel):
    username: str = Field(min_length=1, max_length=16, examples=["FabrizioRomano"],
                          description="X username, with or without @.")
    tier: int = Field(default=3, ge=1, le=4, description="Source tier: 1 official, 2 licensed data, 3 media "
                      "(default: facts need independent corroboration), 4 other.")
    sport_id: uuid.UUID | None = None
    notes: str | None = Field(default=None, max_length=500)


class XAccountPatch(BaseModel):
    expected_version: int
    username: str | None = Field(default=None, min_length=1, max_length=16,
                                 description="Changing it means a different account: it must be verified again.")
    enabled: bool | None = Field(default=None, description="Only verified, public accounts can be enabled.")
    tier: int | None = Field(default=None, ge=1, le=4)
    sport_id: uuid.UUID | None = None
    notes: str | None = Field(default=None, max_length=500)


class XAccountOut(BaseModel):
    id: uuid.UUID
    username: str
    profile_url: str
    display_name: str | None
    x_user_id: str | None
    verified_type: str | None
    protected: bool
    status: Literal["pending", "verified", "not_found", "suspended", "protected", "error"]
    verified_at: datetime | None
    verification_error: str | None
    enabled: bool
    source_id: uuid.UUID
    tier: int
    sport_id: uuid.UUID | None
    since_id: str | None
    last_polled_at: datetime | None
    last_error: str | None
    notes: str | None
    posts: int = 0
    version: int
    created_at: datetime


class XAccountIds(BaseModel):
    account_ids: list[uuid.UUID] | None = Field(default=None, description="Omit for all accounts.")


class XVerifyResult(BaseModel):
    id: uuid.UUID
    username: str
    status: str
    display_name: str | None
    verified_type: str | None
    error: str | None


class XPostOut(ORM):
    id: uuid.UUID
    post_id: str
    account_id: uuid.UUID | None
    author_id: str
    author_name: str | None
    author_username: str
    text: str | None = Field(description="Cleared after the retention period (purged=true).")
    url: str
    lang: str | None
    media: list[dict] = Field(description="References only; media is never downloaded or reused.")
    has_media: bool
    metrics: dict
    published_at: datetime | None
    discovered_at: datetime
    source_item_id: uuid.UUID | None
    story_id: uuid.UUID | None = None
    purged: bool


class XMonitoringIn(BaseModel):
    enabled: bool
    interval_minutes: int | None = Field(default=None, ge=1, le=1440)
    reason: str | None = Field(default=None, max_length=500)


class XMonitoringOut(BaseModel):
    enabled: bool
    set_by: Literal["switch", "env"]
    interval_minutes: int
    changed_by: str | None
    changed_at: str | None
    last_scheduled_run_at: datetime | None
    next_run_at: datetime | None
    paused_until: datetime | None
    pause_reason: str | None


class XUsage(BaseModel):
    requests: int
    posts_read: int
    users_read: int
    estimated_cost_usd: float
    errors: int


class XUsageDay(XUsage):
    date: str


class XDiscoveryStatus(BaseModel):
    token_configured: bool
    monitoring: XMonitoringOut
    accounts: dict[str, int]
    budget: dict[str, Any]
    usage: dict[str, XUsage]
    rate_limit: dict[str, Any]
    recent_errors: list[dict[str, Any]]
    posts: dict[str, int]
