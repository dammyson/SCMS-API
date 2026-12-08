"""Cloudinary as a public image host for platforms that download media by URL (Instagram).

The app keeps its own storage (local or S3). When an image's storage URL is not reachable from the
internet, publishing uploads a copy to Cloudinary and gives the platform its HTTPS ``secure_url``.

Uploads are signed (api_key + SHA-1 signature over the sorted parameters + api_secret, per
Cloudinary's upload API docs) and idempotent: the public_id is derived from the storage key, and
``overwrite=false`` returns the existing image instead of creating another.
"""

from __future__ import annotations

import hashlib
import time

import httpx

from app.config import settings
from app.providers.base import ERROR_PERMANENT, ERROR_TRANSIENT, ProviderError

API = "https://api.cloudinary.com/v1_1"


def configured() -> bool:
    return bool(settings.cloudinary_cloud_name and settings.cloudinary_api_key and settings.cloudinary_api_secret)


def _sign(params: dict[str, str]) -> str:
    payload = "&".join(f"{k}={params[k]}" for k in sorted(params))
    return hashlib.sha1((payload + settings.cloudinary_api_secret).encode()).hexdigest()  # noqa: S324 - API spec


def _error(resp: httpx.Response) -> ProviderError:
    try:
        msg = str((resp.json().get("error") or {}).get("message") or "")[:200]
    except ValueError:
        msg = ""
    kind = ERROR_TRANSIENT if resp.status_code == 429 or resp.status_code >= 500 else ERROR_PERMANENT
    code = "MEDIA_HOST_AUTH" if resp.status_code in (401, 403) else f"MEDIA_HOST_HTTP_{resp.status_code}"
    return ProviderError(kind, code, "Cloudinary refused the request" + (f" ({msg})" if msg else ""),
                         http_status=resp.status_code)


def upload(key: str, data: bytes, mime: str, client: httpx.Client | None = None) -> str:
    """Upload (once) and return the public HTTPS URL of the image stored under ``key``."""
    if not configured():
        raise ProviderError(ERROR_PERMANENT, "MEDIA_HOST_NOT_CONFIGURED", "Cloudinary credentials are not set")
    params = {"public_id": hashlib.sha256(key.encode()).hexdigest()[:40], "overwrite": "false",
              "timestamp": str(int(time.time()))}
    if settings.cloudinary_folder:
        params["folder"] = settings.cloudinary_folder
    form = {**params, "api_key": settings.cloudinary_api_key, "signature": _sign(params)}
    ext = {"image/jpeg": "jpg", "image/png": "png"}.get(mime, "bin")
    own = client is None
    c = client or httpx.Client(timeout=httpx.Timeout(60.0, connect=10.0))
    try:
        resp = c.post(f"{API}/{settings.cloudinary_cloud_name}/image/upload", data=form,
                      files={"file": (f"image.{ext}", data, mime)})
    except httpx.HTTPError as e:
        raise ProviderError(ERROR_TRANSIENT, "MEDIA_HOST_UNREACHABLE", "Cloudinary could not be reached") from e
    finally:
        if own:
            c.close()
    if resp.status_code >= 400:
        raise _error(resp)
    url = resp.json().get("secure_url")
    if not url:
        raise ProviderError(ERROR_TRANSIENT, "MEDIA_HOST_NO_URL", "Cloudinary returned no image URL")
    return url


def ping(client: httpx.Client | None = None) -> dict:
    """Read-only credential check (Admin API ``/usage``). Never uploads; never returns secrets."""
    if not configured():
        return {"configured": False, "ok": False, "problem": "Set the Cloudinary cloud name, API key and secret"}
    own = client is None
    c = client or httpx.Client(timeout=httpx.Timeout(20.0, connect=10.0))
    try:
        resp = c.get(f"{API}/{settings.cloudinary_cloud_name}/usage",
                     auth=(settings.cloudinary_api_key, settings.cloudinary_api_secret))
    except httpx.HTTPError:
        return {"configured": True, "ok": False, "problem": "Cloudinary could not be reached"}
    finally:
        if own:
            c.close()
    if resp.status_code >= 400:
        return {"configured": True, "ok": False, "problem": _error(resp).message}
    body = resp.json()
    credits = body.get("credits") or {}
    return {"configured": True, "ok": True, "plan": body.get("plan"),
            "folder": settings.cloudinary_folder or None,
            "storage_used_percent": (body.get("storage") or {}).get("used_percent"),
            "credits": {"used": credits.get("usage"), "limit": credits.get("limit"),
                        "used_percent": credits.get("used_percent")} if credits else None}
