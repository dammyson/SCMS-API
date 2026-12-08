from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.orm import Session

from app.core.logging import redact, request_id_var, trace_id_var
from app.models import AuditEvent


def audit(
    db: Session,
    *,
    actor_id: uuid.UUID | None,
    action: str,
    entity_type: str,
    entity_id: uuid.UUID | None,
    summary: dict[str, Any] | None = None,
) -> AuditEvent:
    """Record a privileged action in the same transaction as the change itself."""
    ev = AuditEvent(
        actor_id=actor_id,
        actor_type="user" if actor_id else "system",
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        summary=redact(summary or {}),
        correlation_id=request_id_var.get() or trace_id_var.get(),
    )
    db.add(ev)
    return ev
