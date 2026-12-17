import hmac
import os
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy.orm import Session

from core.logger import get_logger
from database.database import get_db
from database.database_models import AuthSessions, TenantMemberships, Tenants, Users
from dependencies.auth import AuthenticatedUser, get_current_user
from schemas.pydantic_models import LoginModel, LoginResponse, SwitchTenantModel
from utils.audit import record_audit_log
from utils.jwt import (
    create_access_token,
    create_refresh_token,
    decode_token,
    hash_refresh_token,
)
from utils.phone import normalize_phone
from utils.rate_limit import login_rate_limiter, refresh_rate_limiter
from utils.security import verify_password

logger = get_logger(__name__)
router = APIRouter(prefix="/auth", tags=["Auth"])

IS_VERCEL = os.getenv("VERCEL") is not None


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _set_refresh_cookie(response: Response, refresh_token: str) -> None:
    response.set_cookie(
        key="refresh_token",
        value=refresh_token,
        httponly=True,
        secure=IS_VERCEL,
        samesite="none" if IS_VERCEL else "lax",
        max_age=60 * 60 * 24 * 30,
    )


def _clear_refresh_cookie(response: Response) -> None:
    response.delete_cookie(
        key="refresh_token",
        httponly=True,
        samesite="none" if IS_VERCEL else "lax",
        secure=IS_VERCEL,
    )


def _user_tenants(db: Session, user_id: uuid.UUID) -> list[dict]:
    rows = (
        db.query(Tenants, TenantMemberships)
        .join(TenantMemberships, TenantMemberships.tenant_id == Tenants.id)
        .filter(
            TenantMemberships.user_id == user_id,
            TenantMemberships.is_active.is_(True),
            Tenants.is_active.is_(True),
        )
        .order_by(Tenants.name.asc())
        .all()
    )
    return [
        {
            "id": str(t.id),
            "name": t.name,
            "slug": t.slug,
            "logo_url": t.logo_url,
            "role": m.role.value,
            "whatsapp_enabled": bool(t.whatsapp_enabled),
        }
        for t, m in rows
    ]


def _issue_session_tokens(
    *,
    user: Users,
    session_id: uuid.UUID,
    active_tenant: dict | None,
) -> tuple[str, str]:
    tenant_id = active_tenant["id"] if active_tenant else None
    role = active_tenant["role"] if active_tenant else None
    access_token = create_access_token({
        "sub": str(user.id),
        "tenant_id": tenant_id,
        "role": role,
        "is_super_admin": bool(user.is_super_admin),
        "sid": str(session_id),
    })
    refresh_token = create_refresh_token({
        "sub": str(user.id),
        "tenant_id": tenant_id,
        "sid": str(session_id),
    })
    return access_token, refresh_token


@router.post("/login", response_model=LoginResponse)
def login(data: LoginModel, request: Request, response: Response, db: Session = Depends(get_db)):
    phone = normalize_phone(data.phone_number)
    ip = _client_ip(request)
    login_rate_limiter.check(f"login:{ip}:{phone}")

    logger.info("Login attempt started | phone=%s", phone)
    user = db.query(Users).filter(Users.phone_number == phone).first()
    if not user and data.phone_number.strip() != phone:
        user = db.query(Users).filter(Users.phone_number == data.phone_number.strip()).first()

    if not user:
        logger.warning("Login failed | reason=user_not_found")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid Credentials")

    if not user.is_active:
        logger.warning("Login failed | reason=inactive_user | user_id=%s", user.id)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Inactive user")

    if not verify_password(data.password, user.password):
        logger.warning("Login failed | reason=incorrect_password | user_id=%s", user.id)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Incorrect password")

    tenants = _user_tenants(db, user.id)
    active_tenant: dict | None = None

    if data.tenant_id:
        requested = str(data.tenant_id)
        active_tenant = next((t for t in tenants if t["id"] == requested), None)
        if not active_tenant:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You do not have access to this workspace")
    elif tenants:
        if user.last_tenant_id:
            active_tenant = next((t for t in tenants if t["id"] == str(user.last_tenant_id)), None)
        if not active_tenant:
            active_tenant = tenants[0]

    if not active_tenant and not user.is_super_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="No active workspace assigned")

    if active_tenant:
        user.last_tenant_id = uuid.UUID(active_tenant["id"])

    now = datetime.now(timezone.utc)
    session_id = uuid.uuid4()
    access_token, refresh_token = _issue_session_tokens(
        user=user,
        session_id=session_id,
        active_tenant=active_tenant,
    )
    auth_session = AuthSessions(
        id=session_id,
        user_id=user.id,
        tenant_id=uuid.UUID(active_tenant["id"]) if active_tenant else None,
        refresh_token_hash=hash_refresh_token(refresh_token),
        expires_at=now + timedelta(days=30),
        last_used_at=now,
    )
    db.add(auth_session)
    db.commit()

    _set_refresh_cookie(response, refresh_token)
    logger.info(
        "Login successful | user_id=%s | tenant_id=%s | super_admin=%s",
        user.id,
        active_tenant["id"] if active_tenant else None,
        user.is_super_admin,
    )

    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "token_type": "bearer",
        "active_tenant": active_tenant,
        "tenants": tenants,
        "is_super_admin": bool(user.is_super_admin),
    }


@router.get("/tenants")
def list_my_tenants(
    auth_user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    tenants = _user_tenants(db, auth_user.user_id)
    return {
        "active_tenant_id": str(auth_user.tenant_id) if auth_user.tenant_id else None,
        "tenants": tenants,
        "is_super_admin": auth_user.is_super_admin,
    }


@router.post("/switch-tenant", response_model=LoginResponse)
def switch_tenant(
    payload: SwitchTenantModel,
    response: Response,
    auth_user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    tenants = _user_tenants(db, auth_user.user_id)
    target = next((t for t in tenants if t["id"] == str(payload.tenant_id)), None)
    if not target:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You do not have access to this workspace")

    user = auth_user.user
    now = datetime.now(timezone.utc)
    user.last_tenant_id = uuid.UUID(target["id"])

    auth_session = None
    if auth_user.session_id:
        auth_session = (
            db.query(AuthSessions)
            .filter(AuthSessions.id == auth_user.session_id, AuthSessions.user_id == user.id)
            .first()
        )

    if not auth_session or auth_session.revoked_at is not None:
        auth_session = AuthSessions(
            id=uuid.uuid4(),
            user_id=user.id,
            tenant_id=uuid.UUID(target["id"]),
            refresh_token_hash="",
            expires_at=now + timedelta(days=30),
            last_used_at=now,
        )
        db.add(auth_session)

    access_token, refresh_token = _issue_session_tokens(
        user=user,
        session_id=auth_session.id,
        active_tenant=target,
    )
    auth_session.tenant_id = uuid.UUID(target["id"])
    auth_session.refresh_token_hash = hash_refresh_token(refresh_token)
    auth_session.expires_at = now + timedelta(days=30)
    auth_session.last_used_at = now

    record_audit_log(
        db,
        action="workspace.switch",
        resource_type="tenant",
        resource_id=target["id"],
        tenant_id=target["id"],
        actor_user_id=user.id,
        metadata={"role": target["role"]},
    )
    db.commit()

    _set_refresh_cookie(response, refresh_token)
    logger.info("Workspace switched | user_id=%s | tenant_id=%s", user.id, target["id"])

    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "token_type": "bearer",
        "active_tenant": target,
        "tenants": tenants,
        "is_super_admin": bool(user.is_super_admin),
    }


@router.post("/refresh")
def refresh_access_token(request: Request, response: Response, db: Session = Depends(get_db)):
    refresh_rate_limiter.check(f"refresh:{_client_ip(request)}")

    refresh_token = None
    auth_header = request.headers.get("Authorization")
    if auth_header and auth_header.startswith("Bearer "):
        refresh_token = auth_header.split(" ", 1)[1].strip()
    if not refresh_token:
        refresh_token = request.cookies.get("refresh_token")

    if not refresh_token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Refresh token missing")

    payload = decode_token(refresh_token)
    if not payload:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token")
    if payload.get("type") != "refresh":
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token type")

    try:
        user_id = uuid.UUID(str(payload.get("sub")))
        session_id = uuid.UUID(str(payload.get("sid")))
    except (ValueError, TypeError):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token")

    now = datetime.now(timezone.utc)
    auth_session = db.query(AuthSessions).filter(AuthSessions.id == session_id).first()
    if not auth_session or auth_session.user_id != user_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Session not found")

    if auth_session.revoked_at is not None or auth_session.expires_at <= now:
        # Refresh token reuse or expired session: revoke all user sessions defensively on reuse.
        if auth_session.revoked_at is not None:
            db.query(AuthSessions).filter(
                AuthSessions.user_id == user_id,
                AuthSessions.revoked_at.is_(None),
            ).update({"revoked_at": now})
            db.commit()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Session expired or revoked")

    presented_hash = hash_refresh_token(refresh_token)
    if not hmac.compare_digest(presented_hash, auth_session.refresh_token_hash):
        # Token reuse detected: revoke this session and all sibling sessions for safety.
        db.query(AuthSessions).filter(
            AuthSessions.user_id == user_id,
            AuthSessions.revoked_at.is_(None),
        ).update({"revoked_at": now})
        db.commit()
        logger.warning("Refresh token reuse detected | user_id=%s | session_id=%s", user_id, session_id)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token")

    user = db.query(Users).filter(Users.id == user_id).first()
    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found")
    if not user.is_active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Inactive user")

    tenants = _user_tenants(db, user.id)
    active_tenant: dict | None = None
    if auth_session.tenant_id:
        active_tenant = next((t for t in tenants if t["id"] == str(auth_session.tenant_id)), None)
        if not active_tenant:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Workspace is deactivated or access revoked",
            )
    elif not user.is_super_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="No active workspace")

    access_token, new_refresh_token = _issue_session_tokens(
        user=user,
        session_id=auth_session.id,
        active_tenant=active_tenant,
    )
    auth_session.refresh_token_hash = hash_refresh_token(new_refresh_token)
    auth_session.last_used_at = now
    auth_session.expires_at = now + timedelta(days=30)
    db.commit()

    _set_refresh_cookie(response, new_refresh_token)
    logger.info("Access token refreshed | user_id=%s | tenant_id=%s", user.id, active_tenant["id"] if active_tenant else None)

    return {
        "access_token": access_token,
        "refresh_token": new_refresh_token,
        "token_type": "bearer",
        "active_tenant": active_tenant,
        "tenants": tenants,
        "is_super_admin": bool(user.is_super_admin),
    }


@router.post("/logout")
def logout(request: Request, response: Response, db: Session = Depends(get_db)):
    now = datetime.now(timezone.utc)
    token = None
    auth_header = request.headers.get("Authorization")
    if auth_header and auth_header.startswith("Bearer "):
        token = auth_header.split(" ", 1)[1].strip()
    if not token:
        token = request.cookies.get("refresh_token")

    if token:
        payload = decode_token(token)
        sid = payload.get("sid") if payload else None
        if sid:
            try:
                session_uuid = uuid.UUID(str(sid))
                db.query(AuthSessions).filter(
                    AuthSessions.id == session_uuid,
                    AuthSessions.revoked_at.is_(None),
                ).update({"revoked_at": now})
                db.commit()
            except (ValueError, TypeError):
                pass

    _clear_refresh_cookie(response)
    return {"message": "Logout successful"}


@router.post("/logout-all")
def logout_all(
    response: Response,
    auth_user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    now = datetime.now(timezone.utc)
    db.query(AuthSessions).filter(
        AuthSessions.user_id == auth_user.user_id,
        AuthSessions.revoked_at.is_(None),
    ).update({"revoked_at": now})
    record_audit_log(
        db,
        action="auth.logout_all",
        resource_type="user",
        resource_id=auth_user.user_id,
        actor_user_id=auth_user.user_id,
    )
    db.commit()
    _clear_refresh_cookie(response)
    return {"message": "All sessions revoked"}
