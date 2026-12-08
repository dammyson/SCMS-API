"""Which adapter serves a platform.

Two questions, answered separately so real accounts can be connected and checked while posting
stays simulated:

* ``get_provider``: who publishes, reconciles and reads metrics. Real only when PUBLISH_MODE=live
  or the platform is in PUBLISH_LIVE_PLATFORMS, so no post leaves the system until the owner
  enables it.
* ``get_auth_provider``: who connects accounts and refreshes, revokes or verifies their tokens.
  Real when PUBLISH_MODE=live or the platform is in OAUTH_LIVE_PLATFORMS. These calls never post.
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from app.config import settings
from app.core.secrets import get_secret
from app.providers.base import ProviderAdapter
from app.providers.meta import FacebookPageAdapter, InstagramAdapter
from app.providers.mock import MockProvider
from app.providers.x import XAdapter


def _real(db: Session, platform: str) -> ProviderAdapter:
    if platform == "x":
        return XAdapter(settings.x_api_base, settings.x_client_id, get_secret(db, settings.x_client_secret_ref),
                        scopes=settings.x_scopes.split() or None)
    if platform == "instagram":
        return InstagramAdapter(settings.meta_graph_version, settings.instagram_app_id,
                                get_secret(db, settings.instagram_app_secret_ref), host=settings.instagram_graph_host)
    if platform == "facebook":
        return FacebookPageAdapter(settings.meta_graph_version, settings.meta_app_id,
                                   get_secret(db, settings.meta_app_secret_ref))
    raise ValueError(f"unsupported platform {platform}")


def publish_is_live(platform: str) -> bool:
    return settings.publish_mode == "live" or platform in settings.publish_live_platforms


def auth_is_live(platform: str) -> bool:
    return publish_is_live(platform) or platform in settings.oauth_live_platforms


def get_provider(db: Session, platform: str) -> ProviderAdapter:
    """Publishing adapter. Simulated unless PUBLISH_MODE=live or the platform is in PUBLISH_LIVE_PLATFORMS."""
    return _real(db, platform) if publish_is_live(platform) else MockProvider(platform)


def get_auth_provider(db: Session, platform: str) -> ProviderAdapter:
    """Account-connection adapter (OAuth, refresh, revoke, verify). Never publishes."""
    return _real(db, platform) if auth_is_live(platform) else MockProvider(platform)


def live_platforms() -> list[str]:
    """Platforms whose posts really leave the system."""
    return [p for p in ("x", "instagram", "facebook") if publish_is_live(p)]
