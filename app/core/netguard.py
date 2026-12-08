"""Outbound fetch guard for ingestion: host allowlist, SSRF/private-IP protection, redirect,
size, timeout and retry limits. All fetched content is treated as untrusted data."""

from __future__ import annotations

import ipaddress
import socket
import time
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

import httpx

from app.config import settings
from app.core.backoff import backoff_seconds


class FetchBlocked(Exception):
    """The request was refused by policy (never retried)."""


class FetchFailed(Exception):
    def __init__(self, message: str, status: int | None = None, transient: bool = False):
        super().__init__(message)
        self.status, self.transient = status, transient


@dataclass
class FetchResponse:
    url: str
    status: int
    headers: dict[str, str]
    body: bytes


def host_allowed(host: str, allowlist: list[str]) -> bool:
    host = host.lower().rstrip(".")
    for entry in [*allowlist, *settings.ingest_global_allowed_hosts]:
        entry = entry.lower().lstrip("*.").rstrip(".")
        if host == entry or host.endswith("." + entry):
            return True
    return False


def _check_ip(ip: str) -> None:
    addr = ipaddress.ip_address(ip)
    if settings.ingest_allow_private_networks:
        return
    if (addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_multicast
            or addr.is_reserved or addr.is_unspecified or
            (isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped
             and not addr.ipv4_mapped.is_global)):
        raise FetchBlocked("destination resolves to a non-public address")


def check_url(url: str, allowlist: list[str]) -> None:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise FetchBlocked("only http(s) URLs are allowed")
    if parts.username or parts.password:
        raise FetchBlocked("credentials in URLs are not allowed")
    host = parts.hostname or ""
    if not host or not host_allowed(host, allowlist):
        raise FetchBlocked(f"host '{host}' is not on the source allowlist")
    port = parts.port or (443 if parts.scheme == "https" else 80)
    if port not in (80, 443) and not settings.ingest_allow_private_networks:
        raise FetchBlocked("non-standard ports are not allowed")
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror as e:
        raise FetchFailed("DNS resolution failed", transient=True) from e
    for info in infos:
        _check_ip(info[4][0])


def safe_get(url: str, allowlist: list[str], headers: dict[str, str] | None = None,
             params: dict | None = None, client: httpx.Client | None = None) -> FetchResponse:
    """GET with bounded timeout, body size, redirects and retries (429/5xx with Retry-After)."""
    own_client = client is None
    client = client or httpx.Client(timeout=settings.ingest_timeout_seconds, follow_redirects=False,
                                    headers={"User-Agent": "sports-newsroom-ingest/1.0"})
    try:
        attempt = 0
        while True:
            attempt += 1
            try:
                return _get_once(client, url, allowlist, headers, params)
            except FetchFailed as e:
                if not e.transient or attempt >= settings.ingest_max_retries:
                    raise
                retry_after = getattr(e, "retry_after", None)
                time.sleep(backoff_seconds(attempt, 1.0, 20.0, retry_after))
    finally:
        if own_client:
            client.close()


def _get_once(client, url, allowlist, headers, params) -> FetchResponse:
    current = url
    for _ in range(settings.ingest_max_redirects + 1):
        check_url(current, allowlist)
        try:
            with client.stream("GET", current, headers=headers, params=params) as resp:
                if resp.is_redirect:
                    loc = resp.headers.get("location")
                    if not loc:
                        raise FetchFailed("redirect without location", resp.status_code)
                    current, params = urljoin(current, loc), None
                    continue
                if resp.status_code == 429 or resp.status_code >= 500:
                    err = FetchFailed(f"upstream status {resp.status_code}", resp.status_code, transient=True)
                    ra = resp.headers.get("retry-after")
                    err.retry_after = float(ra) if ra and ra.isdigit() else None  # type: ignore[attr-defined]
                    raise err
                if resp.status_code >= 400:
                    raise FetchFailed(f"upstream status {resp.status_code}", resp.status_code)
                declared = resp.headers.get("content-length")
                if declared and declared.isdigit() and int(declared) > settings.ingest_max_body_bytes:
                    raise FetchBlocked("response body too large")
                buf = bytearray()
                for chunk in resp.iter_bytes():
                    buf.extend(chunk)
                    if len(buf) > settings.ingest_max_body_bytes:
                        raise FetchBlocked("response body too large")
                return FetchResponse(str(resp.url), resp.status_code, dict(resp.headers), bytes(buf))
        except httpx.TimeoutException as e:
            raise FetchFailed("upstream timeout", transient=True) from e
        except httpx.TransportError as e:
            raise FetchFailed("upstream connection error", transient=True) from e
    raise FetchBlocked("too many redirects")
