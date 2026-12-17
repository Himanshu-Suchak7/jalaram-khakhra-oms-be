from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.orm import Session

from database.database_models import AuditLogs


def record_audit_log(
    db: Session,
    *,
    action: str,
    resource_type: str,
    resource_id: str | uuid.UUID | None = None,
    tenant_id: str | uuid.UUID | None = None,
    actor_user_id: str | uuid.UUID | None = None,
    metadata: dict[str, Any] | None = None,
) -> None:
    """Append an audit log entry. Never pass passwords, tokens, or credentials in metadata."""
    entry = AuditLogs(
        tenant_id=uuid.UUID(str(tenant_id)) if tenant_id else None,
        actor_user_id=uuid.UUID(str(actor_user_id)) if actor_user_id else None,
        action=action,
        resource_type=resource_type,
        resource_id=str(resource_id) if resource_id is not None else None,
        details=metadata,
    )
    db.add(entry)
