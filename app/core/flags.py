from __future__ import annotations

from sqlalchemy.orm import Session

from app.models import SystemFlag

PUBLISHING_PAUSED = "publishing_paused"


def get_flag(db: Session, key: str) -> dict:
    f = db.get(SystemFlag, key)
    return dict(f.value) if f else {}


def set_flag(db: Session, key: str, value: dict) -> None:
    f = db.get(SystemFlag, key)
    if f:
        f.value = value
    else:
        db.add(SystemFlag(key=key, value=value))


def publishing_paused(db: Session) -> bool:
    return bool(get_flag(db, PUBLISHING_PAUSED).get("paused"))
