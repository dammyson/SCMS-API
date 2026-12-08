from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Annotated, TypeVar

from fastapi import Depends, Header
from sqlalchemy.orm import Session

from app.core.errors import Forbidden, NotFound, Unauthenticated
from app.core.security import decode_access_token
from app.db import get_db
from app.domain.states import UserStatus
from app.models import User

DB = Annotated[Session, Depends(get_db)]


def current_user(db: DB, authorization: Annotated[str | None, Header()] = None) -> User:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise Unauthenticated("Missing bearer token.")
    user_id = decode_access_token(authorization.split(" ", 1)[1].strip())
    if not user_id:
        raise Unauthenticated("Invalid or expired token.")
    user = db.get(User, user_id)
    if not user or user.status != UserStatus.active:
        raise Unauthenticated("Account is not active.")
    return user


CurrentUser = Annotated[User, Depends(current_user)]


def require(*perms: str) -> Callable[..., User]:
    def dep(user: CurrentUser) -> User:
        missing = [p for p in perms if p not in user.permissions]
        if missing:
            raise Forbidden("You do not have permission for this action.", details=[{"missing": missing}])
        return user

    return dep


T = TypeVar("T")


def get_or_404(db: Session, model: type[T], id_: uuid.UUID, label: str | None = None) -> T:
    obj = db.get(model, id_)
    if obj is None:
        raise NotFound(f"{label or model.__name__} not found.")
    return obj
