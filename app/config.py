"""Application settings.

All configuration comes from environment variables (or a local ``.env`` file).
Staging and production must use separate values for every credential, database,
bucket, queue and social account (see ``.env.example``).
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- environment -------------------------------------------------------
    env: Literal["dev", "test", "staging", "prod"] = "dev"
    app_name: str = "AI Sports Media Backend"
    api_prefix: str = "/api/v1"
    public_base_url: str = "http://localhost:8000"
    # Browser origins allowed to call the API directly (e.g. the newsroom UI when it is not served
    # through a same-origin proxy). Empty = no CORS headers. JSON list in the env: '["https://ui.example"]'.
    cors_origins: list[str] = []
    log_level: str = "INFO"
    log_json: bool = True

    # --- persistence --------------------------------------------------------
    # PostgreSQL connection, one setting per part. POSTGRES_HOST may be a hostname or, for a local
    # server, a Unix socket directory such as /tmp. Empty port / SSL mode use the libpq defaults.
    postgres_host: str = "localhost"
    postgres_port: str = ""
    postgres_db: str = "aisocial"
    postgres_user: str = ""
    postgres_password: str = ""
    postgres_ssl_mode: Literal["", "disable", "allow", "prefer", "require", "verify-ca", "verify-full"] = ""
    # Optional full SQLAlchemy URL; when set it overrides the POSTGRES_* values (used by the tests).
    database_url: str = ""
    db_echo: bool = False
    # Empty string means "no Redis": an in-process fallback is used (dev/test only).
    redis_url: str = ""

    @property
    def sqlalchemy_url(self) -> str:
        if self.database_url:
            return self.database_url
        from sqlalchemy.engine import URL

        query = {"host": self.postgres_host}
        if self.postgres_port:
            query["port"] = self.postgres_port
        if self.postgres_ssl_mode:
            query["sslmode"] = self.postgres_ssl_mode
        url = URL.create("postgresql+psycopg", username=self.postgres_user or None,
                         password=self.postgres_password or None, database=self.postgres_db, query=query)
        return url.render_as_string(hide_password=False)

    # --- background work ----------------------------------------------------
    celery_broker_url: str = ""  # defaults to redis_url
    # When true, outbox events run inline after commit instead of via Celery (tests/dev).
    tasks_eager: bool = False

    # --- security -----------------------------------------------------------
    secret_key: str = Field(default="dev-insecure-change-me-0123456789abcdef", min_length=32)
    # Fernet key (urlsafe base64, 32 bytes) used to encrypt the secret store.
    encryption_key: str = ""
    access_token_ttl_minutes: int = 12 * 60
    invite_ttl_hours: int = 72
    allow_self_approval: bool = False
    oauth_state_ttl_seconds: int = 600
    oauth_redirect_allowlist: list[str] = Field(default_factory=list)

    # --- storage ------------------------------------------------------------
    storage_backend: Literal["local", "s3"] = "local"
    local_storage_path: str = "var/storage"
    s3_endpoint_url: str = ""
    # Host that social platforms use to fetch media (must be public HTTPS in live mode).
    s3_public_endpoint_url: str = ""
    s3_bucket: str = "aisocial-media"
    s3_region: str = "us-east-1"
    s3_access_key_id: str = ""
    s3_secret_access_key: str = ""
    signed_url_ttl_seconds: int = 3600
    # Cloudinary: public HTTPS host for images that platforms download by URL (Instagram) when the
    # storage above isn't reachable from the internet. Env names are case-insensitive.
    cloudinary_cloud_name: str = ""
    cloudinary_api_key: str = ""
    cloudinary_api_secret: str = ""
    cloudinary_folder: str = Field("", validation_alias=AliasChoices(
        "CLOUDINARY_FOLDER", "CLOUDINARY_FOLDERNAME", "cloudinary_folder"))
    max_upload_bytes: int = 15 * 1024 * 1024

    # --- AI -----------------------------------------------------------------
    llm_provider: Literal["mock", "anthropic", "openai"] = "mock"
    llm_model: str = "claude-opus-5-5"
    # OpenAI (LLM_PROVIDER=openai): key from OPENAI_API_KEY; any OpenAI-compatible base URL works.
    openai_model: str = "gpt-5-mini"
    openai_base_url: str = "https://api.openai.com/v1"
    llm_effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    llm_max_tokens: int = 16000
    # Price per million tokens used for cost estimates. Set these to your provider's current prices.
    llm_input_cost_per_mtok: float = 4.0
    llm_output_cost_per_mtok: float = 20.0
    # Monthly budgets shown on Usage & Cost (0 = no budget set). Informational: nothing is blocked.
    llm_monthly_budget_usd: float = 0.0
    render_monthly_budget: int = 0
    prompt_version: str = "editorial-v1"
    similarity_block_threshold: float = 0.6

    # --- rendering ----------------------------------------------------------
    render_engine: Literal["pillow", "playwright"] = "pillow"
    # The web app's production build (its dist folder). When set, automated drafts get their card
    # drawn from the app's own designs (SportFlux) in headless Chromium, exactly as Studio draws it.
    card_designs_dir: str | None = None

    # --- ingestion ----------------------------------------------------------
    ingest_timeout_seconds: float = 10.0
    ingest_max_body_bytes: int = 5 * 1024 * 1024
    ingest_max_redirects: int = 3
    ingest_max_retries: int = 3
    # Hosts that every source may fetch from, in addition to its own allowlist.
    ingest_global_allowed_hosts: list[str] = Field(default_factory=list)
    # Disable private-IP checks only for local fixture servers in tests.
    ingest_allow_private_networks: bool = False
    cluster_window_hours: int = 36

    # --- publishing ---------------------------------------------------------
    # dry_run: every platform uses the mock provider, nothing leaves the system.
    # live: real provider adapters are used. Only switch after owner authorisation.
    publish_mode: Literal["dry_run", "live"] = "dry_run"
    publish_max_attempts: int = 5
    # A delivery queued this long without a worker starting it is put back for another try...
    publish_stuck_queued_minutes: int = Field(5, ge=1, le=120)
    # ...unless it is already this late: then it waits for a person (Reschedule or Cancel).
    publish_late_window_minutes: int = Field(30, ge=1, le=1440)
    publish_lease_seconds: int = 300
    publish_backoff_base_seconds: float = 30.0
    publish_backoff_cap_seconds: float = 1800.0
    publish_daily_cap_per_account: int = 50
    automation_auto_publish_enabled: bool = False
    # Platforms whose account connection, token refresh, revoke and verification use the real
    # provider even in dry_run, so real accounts can be connected and checked while every post
    # still goes to the mock provider. Example: OAUTH_LIVE_PLATFORMS=["x"]
    oauth_live_platforms: list[str] = Field(default_factory=list)
    # Platforms that publish for real while PUBLISH_MODE=dry_run, e.g. ["x"]: one platform goes
    # live while the others stay simulated. PUBLISH_MODE=live makes every platform live.
    publish_live_platforms: list[str] = Field(default_factory=list)
    # Refresh access tokens this long before they expire (periodic job + before each send).
    token_refresh_ahead_seconds: int = 900

    # --- provider API versions (pin and verify in developer consoles) -------
    x_api_base: str = "https://api.x.com"
    x_client_id: str = ""
    # Reference to the client secret (env:NAME or db:<id>); a public client leaves it unset.
    x_client_secret_ref: str = "env:X_CLIENT_SECRET"
    # Must match a callback URL registered in the X developer portal exactly. Empty: derived from
    # PUBLIC_BASE_URL. Both /social-accounts/callback/x and /social/oauth/x/callback are served.
    x_redirect_uri: str = ""
    # Space-separated. offline.access is needed for refresh tokens.
    x_scopes: str = "tweet.read tweet.write users.read media.write offline.access"
    # --- X discovery (reading posts from monitored accounts; separate from X publishing) ----------
    # App-only bearer token for GET /2/tweets/search/recent and user lookup. Read-only.
    x_bearer_token_ref: str = "env:X_BEARER_TOKEN"
    # Default for the automated polling switch until it is set from the API (the API wins once set).
    x_discovery_enabled: bool = False
    x_discovery_interval_minutes: int = Field(15, ge=1, le=1440)
    # Spending guard: requests that could take today's (UTC) estimated spend past this are skipped.
    x_discovery_daily_budget_usd: float = Field(1.0, ge=0)
    # Estimated price per resource returned (pay-per-use). Check these against your X developer console.
    x_cost_per_post_read_usd: float = Field(0.005, ge=0)
    x_cost_per_user_read_usd: float = Field(0.010, ge=0)
    # Posts asked for per request (X allows 10-100) and pages followed per account per run.
    x_discovery_max_results: int = Field(10, ge=10, le=100)
    x_discovery_max_pages: int = Field(2, ge=1, le=10)
    # How far back an account's first collection looks (search/recent covers 7 days at most).
    x_discovery_first_lookback_hours: int = Field(6, ge=1, le=168)
    # Discovered post text is kept this long, then cleared (ids and links stay as provenance).
    x_discovery_retention_days: int = Field(30, ge=1, le=365)
    # Whether discovered post text may be given to the AI to extract facts (inference only, never
    # training). Without it, X posts can still be grouped into stories but never drafted from.
    x_discovery_allow_model_input: bool = True
    # Graph API version for every Meta call. META_GRAPH_API_VERSION (or the older META_GRAPH_VERSION).
    meta_graph_version: str = Field("v24.0", validation_alias=AliasChoices(
        "META_GRAPH_API_VERSION", "META_GRAPH_VERSION", "meta_graph_version"))
    meta_app_id: str = ""
    meta_app_secret_ref: str = ""
    meta_config_id: str = ""  # Facebook Login for Business configuration (OAuth connect only)
    instagram_app_id: str = ""
    instagram_app_secret_ref: str = ""
    # Pre-issued Meta credentials (system user / Page tokens), used instead of the OAuth connect flow.
    # Only references are kept here; the token values stay in the environment or .env.
    facebook_page_id: str = ""
    facebook_page_token_ref: str = "env:FACEBOOK_PAGE_ACCESS_TOKEN"
    instagram_account_id: str = ""
    instagram_token_ref: str = "env:INSTAGRAM_ACCESS_TOKEN"
    # Used only to inspect the other tokens (debug_token): type, scopes, expiry. Never to post.
    meta_system_user_token_ref: str = "env:META_SYSTEM_USER_ACCESS_TOKEN"
    # Instagram API host. auto: Instagram-Login tokens (IG...) use graph.instagram.com, Facebook-Login
    # tokens (EAA...) use graph.facebook.com with the Instagram professional account id.
    instagram_graph_host: Literal["auto", "facebook", "instagram"] = "auto"

    # --- bootstrap ---------------------------------------------------------
    bootstrap_admin_email: str = ""
    bootstrap_admin_password: str = ""

    @property
    def broker_url(self) -> str:
        return self.celery_broker_url or self.redis_url or "memory://"


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
