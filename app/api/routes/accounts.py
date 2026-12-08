from __future__ import annotations

import uuid
from html import escape
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from fastapi.responses import HTMLResponse
from sqlalchemy import select

from app.api.deps import DB, get_or_404, require
from app.config import settings
from app.core.errors import AppError
from app.core.rbac import P
from app.models import SocialAccount, User
from app.schemas import AccountVerifyOut, ConnectOut, ReasonIn, SocialAccountOut
from app.services import accounts, meta_integration

router = APIRouter(tags=["social-accounts"])


@router.get("/social-accounts", response_model=list[SocialAccountOut])
def list_accounts(db: DB, _: Annotated[User, Depends(require(P.accounts_read))]):
    return db.scalars(select(SocialAccount).where(SocialAccount.env == settings.env)
                      .order_by(SocialAccount.platform, SocialAccount.display_name)).all()


@router.post("/social-accounts/connect/{platform}", response_model=ConnectOut)
def connect(platform: str, db: DB, user: Annotated[User, Depends(require(P.accounts_manage))]):
    out = accounts.start_connect(db, platform, user.id)
    db.commit()
    return out


@router.get("/social-accounts/callback/{platform}", response_class=HTMLResponse, include_in_schema=True)
@router.get("/social/oauth/{platform}/callback", response_class=HTMLResponse, include_in_schema=False)
def callback(platform: str, db: DB, code: str | None = Query(default=None, max_length=2000),
             state: str | None = Query(default=None, max_length=4000),
             error: str | None = Query(default=None, max_length=200)):
    """OAuth redirect target (unauthenticated by design: the signed state binds it to the user)."""
    if error or not code or not state:
        return HTMLResponse("<h1>Connection cancelled</h1><p>You can close this window.</p>", status_code=400)
    try:
        connected = accounts.complete_connect(db, platform, code, state)
        db.commit()
    except AppError as e:
        db.rollback()
        return HTMLResponse(f"<h1>Connection failed</h1><p>{escape(e.code)}</p><p>{escape(e.message)}</p>",
                            status_code=e.status_code)
    names = ", ".join(a.display_name or a.external_account_id for a in connected)

    return HTMLResponse(f"<h1>Connected</h1><p>{escape(names)}</p><p>You can close this window.</p>")


@router.post("/social-accounts/{account_id}/disconnect")
def disconnect(account_id: uuid.UUID, db: DB, user: Annotated[User, Depends(require(P.accounts_manage))]):
    acct = get_or_404(db, SocialAccount, account_id, "Account")
    result = accounts.disconnect(db, acct, user.id)
    db.commit()
    return {**result, "account": SocialAccountOut.model_validate(acct).model_dump(mode="json")}


@router.post("/social-accounts/{account_id}/verify", response_model=AccountVerifyOut)
def verify(account_id: uuid.UUID, db: DB, user: Annotated[User, Depends(require(P.accounts_manage))]):
    """Read-only token check with the provider (refreshes first if due). Never posts."""
    acct = get_or_404(db, SocialAccount, account_id, "Account")
    result = accounts.verify(db, acct, user.id)
    db.commit()
    return {**result, "account": acct}


@router.post("/social-accounts/{account_id}/pause", response_model=SocialAccountOut)
def pause(account_id: uuid.UUID, body: ReasonIn, db: DB, user: Annotated[User, Depends(require(P.accounts_manage))]):
    acct = get_or_404(db, SocialAccount, account_id, "Account")
    accounts.set_paused(db, acct, True, user.id, body.reason)
    db.commit()
    return acct


@router.post("/social-accounts/{account_id}/resume", response_model=SocialAccountOut)
def resume(account_id: uuid.UUID, body: ReasonIn, db: DB, user: Annotated[User, Depends(require(P.accounts_manage))]):
    acct = get_or_404(db, SocialAccount, account_id, "Account")
    accounts.set_paused(db, acct, False, user.id, body.reason)
    db.commit()
    return acct


@router.get("/integrations/meta/check")
def meta_check(_: Annotated[User, Depends(require(P.accounts_manage))]):
    """Read-only check of the Facebook Page and Instagram credentials in the environment.

    Reports token type, validity, expiry, permissions, the account each token reaches, Instagram's
    publishing quota and what can be published. Never posts; token values are never returned.
    """
    return meta_integration.check_credentials()


@router.post("/integrations/meta/connect")
def meta_connect(db: DB, user: Annotated[User, Depends(require(P.accounts_manage))]):
    """Register the environment's Facebook Page and Instagram account as publishing accounts.

    Read-only towards Meta. The accounts hold references to the environment tokens, not copies.
    """
    out = meta_integration.connect_env_accounts(db, user.id)
    db.commit()
    return out
