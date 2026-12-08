"""Password hashing, session tokens, signed state/URLs and content hashing."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt

from app.config import settings

_SCRYPT = {"n": 2**14, "r": 8, "p": 1, "dklen": 64}


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, **_SCRYPT)
    return "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(dk).decode()


def verify_password(password: str, stored: str | None) -> bool:
    if not stored or not stored.startswith("scrypt$"):
        # constant-ish time even when the user has no password
        hashlib.scrypt(password.encode(), salt=b"0" * 16, **_SCRYPT)
        return False
    _, salt_b64, dk_b64 = stored.split("$")
    dk = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt_b64), **_SCRYPT)
    return hmac.compare_digest(dk, base64.b64decode(dk_b64))


def sha256_hex(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode()
    return hashlib.sha256(data).hexdigest()


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str, ensure_ascii=False)


def content_hash(obj: Any) -> str:
    return sha256_hex(canonical_json(obj))


def random_token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


# --- session tokens ---------------------------------------------------------

def create_access_token(user_id: uuid.UUID) -> str:
    now = datetime.now(UTC)
    payload = {"sub": str(user_id), "iat": now, "exp": now + timedelta(minutes=settings.access_token_ttl_minutes),
               "typ": "access", "env": settings.env}
    return jwt.encode(payload, settings.secret_key, algorithm="HS256")


def decode_access_token(token: str) -> uuid.UUID | None:
    try:
        payload = jwt.decode(token, settings.secret_key, algorithms=["HS256"])
    except jwt.PyJWTError:
        return None
    if payload.get("typ") != "access" or payload.get("env") != settings.env:
        return None
    try:
        return uuid.UUID(payload["sub"])
    except (KeyError, ValueError):
        return None


# --- OAuth state --------------------------------------------------------------

def sign_oauth_state(session_id: uuid.UUID, user_id: uuid.UUID, platform: str) -> str:
    now = datetime.now(UTC)
    return jwt.encode(
        {"sid": str(session_id), "uid": str(user_id), "plt": platform, "env": settings.env, "typ": "oauth_state",
         "iat": now, "exp": now + timedelta(seconds=settings.oauth_state_ttl_seconds),
         "nonce": secrets.token_urlsafe(8)},
        settings.secret_key, algorithm="HS256",
    )


def verify_oauth_state(state: str, platform: str) -> dict | None:
    try:
        payload = jwt.decode(state, settings.secret_key, algorithms=["HS256"])
    except jwt.PyJWTError:
        return None
    if payload.get("typ") != "oauth_state" or payload.get("env") != settings.env or payload.get("plt") != platform:
        return None
    return payload


def pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)[:96]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


# --- signed media URLs (local storage backend) -----------------------------------

def sign_url_params(key: str, expires: int, method: str = "GET") -> str:
    msg = f"{method}\n{key}\n{expires}".encode()
    return hmac.new(settings.secret_key.encode(), msg, hashlib.sha256).hexdigest()


def verify_url_params(key: str, expires: int, sig: str, method: str = "GET") -> bool:
    if expires < int(datetime.now(UTC).timestamp()):
        return False
    return hmac.compare_digest(sign_url_params(key, expires, method), sig)
