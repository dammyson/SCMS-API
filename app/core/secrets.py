"""Secret store. Credentials are referenced by ``secret_ref``; plaintext never lives in normal columns.

Refs:
  * ``env:NAME``  - read from an environment variable (operator-provisioned, e.g. from a vault agent)
  * ``db:<name>`` - Fernet-encrypted row in the ``secrets`` table (written by OAuth callbacks)
"""

from __future__ import annotations

import base64
import hashlib
import os
import uuid
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken
from dotenv import dotenv_values
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings, settings
from app.models import SecretRecord
from app.models.base import utcnow


class SecretError(Exception):
    pass


@lru_cache
def _dotenv() -> dict[str, str | None]:
    """The same .env file Settings reads. Its values aren't exported to os.environ."""
    if settings.env == "test":
        return {}
    env_file = Settings.model_config.get("env_file")
    return dotenv_values(env_file) if isinstance(env_file, str) and os.path.exists(env_file) else {}


def _fernet() -> Fernet:
    key = settings.encryption_key
    if not key:
        if settings.env in ("staging", "prod"):
            raise SecretError("ENCRYPTION_KEY must be set outside dev/test")
        # dev/test: derive a key from the secret key so local runs work
        key = base64.urlsafe_b64encode(hashlib.sha256(settings.secret_key.encode()).digest()).decode()
    return Fernet(key.encode() if isinstance(key, str) else key)


def put_secret(db: Session, value: str, name: str | None = None) -> str:
    ref = f"db:{name or uuid.uuid4().hex}"
    token = _fernet().encrypt(value.encode()).decode()
    rec = db.scalar(select(SecretRecord).where(SecretRecord.ref == ref))
    if rec:
        rec.ciphertext, rec.rotated_at = token, utcnow()
    else:
        db.add(SecretRecord(ref=ref, ciphertext=token))
    return ref


def get_secret(db: Session, ref: str | None) -> str | None:
    if not ref:
        return None
    if ref.startswith("env:"):
        return os.environ.get(ref[4:]) or _dotenv().get(ref[4:]) or None
    if ref.startswith("db:"):
        rec = db.scalar(select(SecretRecord).where(SecretRecord.ref == ref))
        if not rec:
            return None
        try:
            return _fernet().decrypt(rec.ciphertext.encode()).decode()
        except InvalidToken as e:
            raise SecretError("secret could not be decrypted (key rotated?)") from e
    raise SecretError("unsupported secret ref scheme")


def delete_secret(db: Session, ref: str | None) -> None:
    if ref and ref.startswith("db:"):
        rec = db.scalar(select(SecretRecord).where(SecretRecord.ref == ref))
        if rec:
            db.delete(rec)


def validate_ref(ref: str | None) -> None:
    """Reject anything that looks like an inline secret instead of a reference."""
    if ref is None:
        return
    if not (ref.startswith("env:") or ref.startswith("db:")) or len(ref) > 200:
        raise SecretError("secret_ref must be 'env:NAME' or 'db:<id>'")
