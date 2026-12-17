from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from database.database import get_db, set_tenant_rls_context
from database.database_models import AuthSessions, TenantMemberships, Tenants, Users
from utils.jwt import decode_token

security = HTTPBearer()


@dataclass
class AuthenticatedUser:
    user_id: uuid.UUID
    is_super_admin: bool
    tenant_id: uuid.UUID | None
    role: str | None
    session_id: uuid.UUID | None
    user: Users

    # Dict-style accessors for backward compatibility with existing routers.
    def get(self, key: str, default=None):
        mapping = {
            "sub": str(self.user_id),
            "role": self.role,
            "tenant_id": str(self.tenant_id) if self.tenant_id else None,
            "is_super_admin": self.is_super_admin,
            "sid": str(self.session_id) if self.session_id else None,
        }
        return mapping.get(key, default)

    def __getitem__(self, key: str):
        val = self.get(key, _MISSING)
        if val is _MISSING:
            raise KeyError(key)
        return val


@dataclass
class TenantContext:
    user_id: uuid.UUID
    tenant_id: uuid.UUID
    role: str
    is_super_admin: bool
    tenant_name: str
    tenant_slug: str
    whatsapp_enabled: bool
    session_id: uuid.UUID | None

    def get(self, key: str, default=None):
        mapping = {
            "sub": str(self.user_id),
            "role": self.role,
            "tenant_id": str(self.tenant_id),
            "is_super_admin": self.is_super_admin,
            "sid": str(self.session_id) if self.session_id else None,
        }
        return mapping.get(key, default)

    def __getitem__(self, key: str):
        val = self.get(key, _MISSING)
        if val is _MISSING:
            raise KeyError(key)
        return val


_MISSING = object()


def _parse_uuid(value) -> uuid.UUID | None:
    if not value:
        return None
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError):
        return None


def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: Session = Depends(get_db),
) -> AuthenticatedUser:
    token = credentials.credentials
    payload = decode_token(token)

    if not payload:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
        )
    if payload.get("type") != "access":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token type",
        )

    user_id = _parse_uuid(payload.get("sub"))
    if not user_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token subject")

    user = db.query(Users).filter(Users.id == user_id).first()
    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found")
    if not user.is_active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Inactive user")

    session_id = _parse_uuid(payload.get("sid"))
    if session_id is not None:
        auth_session = db.query(AuthSessions).filter(AuthSessions.id == session_id).first()
        now = datetime.now(timezone.utc)
        if (
            not auth_session
            or auth_session.user_id != user.id
            or auth_session.revoked_at is not None
            or auth_session.expires_at <= now
        ):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Session expired or revoked",
            )

    tenant_id = _parse_uuid(payload.get("tenant_id"))
    role = payload.get("role")

    return AuthenticatedUser(
        user_id=user.id,
        is_super_admin=bool(user.is_super_admin),
        tenant_id=tenant_id,
        role=role,
        session_id=session_id,
        user=user,
    )


def get_tenant_context(
    auth_user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> TenantContext:
    if not auth_user.tenant_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No active workspace selected",
        )

    row = (
        db.query(Tenants, TenantMemberships)
        .join(TenantMemberships, TenantMemberships.tenant_id == Tenants.id)
        .filter(
            Tenants.id == auth_user.tenant_id,
            TenantMemberships.user_id == auth_user.user_id,
        )
        .first()
    )
    if not row:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have access to this workspace",
        )

    tenant, membership = row
    if not tenant.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This workspace is deactivated",
        )
    if not membership.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your access to this workspace is deactivated",
        )

    # Set PostgreSQL transaction-local tenant context for Row-Level Security.
    set_tenant_rls_context(db, tenant.id)

    return TenantContext(
        user_id=auth_user.user_id,
        tenant_id=tenant.id,
        role=membership.role.value,
        is_super_admin=auth_user.is_super_admin,
        tenant_name=tenant.name,
        tenant_slug=tenant.slug,
        whatsapp_enabled=bool(tenant.whatsapp_enabled),
        session_id=auth_user.session_id,
    )
