import uuid

from fastapi import APIRouter, File, Form, HTTPException, Query, UploadFile
from fastapi.params import Depends
from sqlalchemy import func, or_
from sqlalchemy.orm import Session
from starlette import status

from core.logger import get_logger
from database.database import get_db
from database.database_models import TenantMemberships, Tenants, UserRole, Users
from dependencies.auth import AuthenticatedUser, TenantContext, get_current_user, get_tenant_context
from dependencies.roles import admin_required
from routers.auth import _user_tenants
from schemas.pydantic_models import ChangePasswordModel, CreateUserModel, UpdateUserRoleModel
from utils.audit import record_audit_log
from utils.phone import normalize_phone
from utils.security import hash_password
from utils.storage import upload_image
from utils.ttl_cache import TTLCache

logger = get_logger(__name__)
router = APIRouter(prefix="/users", tags=["Users"])

ALLOWED_IMAGE_TYPES = {"image/png", "image/jpeg", "image/jpg", "image/webp"}

_users_cache: TTLCache[dict] = TTLCache(ttl_seconds=5, maxsize=256)


def _active_tenant_admin_count(db: Session, tenant_id: uuid.UUID, exclude_user_id: uuid.UUID | None = None) -> int:
    q = db.query(func.count(TenantMemberships.id)).filter(
        TenantMemberships.tenant_id == tenant_id,
        TenantMemberships.is_active.is_(True),
        TenantMemberships.role == UserRole.ADMIN,
    )
    if exclude_user_id:
        q = q.filter(TenantMemberships.user_id != exclude_user_id)
    return int(q.scalar() or 0)


@router.get("/")
def get_users(
    limit: int = Query(200, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    ctx: TenantContext = Depends(admin_required),
):
    logger.info("Fetching users list | tenant_id=%s | requested_by=%s", ctx.tenant_id, ctx.user_id)
    cache_key = ("users_v3", str(ctx.tenant_id), int(limit), int(offset))

    def _compute() -> dict:
        rows = (
            db.query(
                Users.id,
                Users.name,
                Users.email,
                Users.phone_number,
                Users.profile_picture,
                Users.is_active.label("user_is_active"),
                TenantMemberships.role,
                TenantMemberships.is_active.label("membership_is_active"),
            )
            .join(TenantMemberships, TenantMemberships.user_id == Users.id)
            .filter(TenantMemberships.tenant_id == ctx.tenant_id)
            .order_by(TenantMemberships.created_at.desc())
            .limit(limit)
            .offset(offset)
            .all()
        )

        response = [
            {
                "id": str(r.id),
                "name": r.name,
                "email": r.email,
                "phone_number": r.phone_number,
                "role": r.role.value,
                "is_active": bool(r.membership_is_active and r.user_is_active),
                "profile_picture": r.profile_picture,
            }
            for r in rows
        ]
        return {"users": response, "total": len(response)}

    return _users_cache.get_or_set(cache_key, _compute)


@router.post("/")
def create_user(
    data: CreateUserModel,
    db: Session = Depends(get_db),
    ctx: TenantContext = Depends(admin_required),
):
    phone = normalize_phone(data.phone_number)
    if not phone:
        raise HTTPException(status_code=422, detail="Valid phone number is required")

    logger.info("Adding user/member | tenant_id=%s | requested_by=%s", ctx.tenant_id, ctx.user_id)
    existing_user = db.query(Users).filter(Users.phone_number == phone).first()

    if existing_user:
        # Attach existing global user without overwriting their global password/profile.
        # If this was a legacy soft-deleted account with no active workspaces, reactivate it.
        if not existing_user.is_active and not _user_tenants(db, existing_user.id):
            existing_user.is_active = True
        existing_membership = (
            db.query(TenantMemberships)
            .filter(
                TenantMemberships.tenant_id == ctx.tenant_id,
                TenantMemberships.user_id == existing_user.id,
            )
            .first()
        )
        if existing_membership and existing_membership.is_active:
            raise HTTPException(status_code=400, detail="User with this phone number already exists in this workspace")
        if existing_membership:
            existing_membership.is_active = True
            existing_membership.role = UserRole(data.role)
            membership = existing_membership
        else:
            membership = TenantMemberships(
                tenant_id=ctx.tenant_id,
                user_id=existing_user.id,
                role=UserRole(data.role),
                is_active=True,
            )
            db.add(membership)
            db.flush()
        user = existing_user
        attached_existing = True
    else:
        if not data.name or not data.password:
            raise HTTPException(
                status_code=422,
                detail="Name and password are required for a new user",
            )
        user = Users(
            name=data.name.strip(),
            phone_number=phone,
            is_active=True,
            is_super_admin=False,
            password=hash_password(data.password),
            last_tenant_id=ctx.tenant_id,
        )
        db.add(user)
        db.flush()
        membership = TenantMemberships(
            tenant_id=ctx.tenant_id,
            user_id=user.id,
            role=UserRole(data.role),
            is_active=True,
        )
        db.add(membership)
        db.flush()
        attached_existing = False

    record_audit_log(
        db,
        action="membership.create",
        resource_type="tenant_membership",
        resource_id=membership.id,
        tenant_id=ctx.tenant_id,
        actor_user_id=ctx.user_id,
        metadata={"user_id": str(user.id), "role": data.role, "attached_existing": attached_existing},
    )
    db.commit()
    db.refresh(user)

    return {
        "message": "User added to workspace successfully" if attached_existing else "User created successfully",
        "attached_existing": attached_existing,
        "user": {
            "id": str(user.id),
            "name": user.name,
            "phone_number": user.phone_number,
            "role": membership.role.value,
            "is_active": bool(membership.is_active),
        },
    }


@router.get("/me", status_code=status.HTTP_200_OK)
def me(auth_user: AuthenticatedUser = Depends(get_current_user), db: Session = Depends(get_db)):
    user = auth_user.user
    tenants = _user_tenants(db, user.id)
    active_tenant = None
    role = None
    if auth_user.tenant_id:
        active_tenant = next((t for t in tenants if t["id"] == str(auth_user.tenant_id)), None)
        if active_tenant:
            role = active_tenant["role"]

    return {
        "id": str(user.id),
        "name": user.name,
        "phone_number": user.phone_number,
        "email": user.email,
        "role": role,
        "is_active": bool(user.is_active),
        "is_super_admin": bool(user.is_super_admin),
        "profile_picture": user.profile_picture,
        "active_tenant": active_tenant,
        "tenants": tenants,
    }


@router.patch("/me", status_code=status.HTTP_200_OK)
def edit_profile(
    name: str | None = Form(None),
    phone_number: str | None = Form(None),
    email: str | None = Form(None),
    profile_picture: UploadFile | None = File(None),
    db: Session = Depends(get_db),
    auth_user: AuthenticatedUser = Depends(get_current_user),
):
    user = auth_user.user
    normalized_phone = normalize_phone(phone_number) if phone_number is not None else None
    clean_email = email.strip() if email else None

    if normalized_phone or clean_email:
        existing = db.query(Users).filter(
            Users.id != user.id,
            or_(
                Users.phone_number == normalized_phone if normalized_phone else False,
                Users.email == clean_email if clean_email else False,
            ),
        ).first()
        if existing:
            raise HTTPException(status_code=400, detail="Phone number or email already in use")

    if name is not None:
        user.name = name.strip()
    if normalized_phone is not None:
        user.phone_number = normalized_phone
    if email is not None:
        user.email = clean_email
    if profile_picture:
        if profile_picture.content_type not in ALLOWED_IMAGE_TYPES:
            raise HTTPException(status_code=400, detail="Invalid image type. Allowed: png, jpg, jpeg, webp")
        user.profile_picture = upload_image(
            profile_picture,
            folder="profile-pictures",
            tenant_id=auth_user.tenant_id,
        )

    db.commit()
    db.refresh(user)

    return {
        "message": "User profile updated successfully",
        "user": {
            "id": str(user.id),
            "name": user.name,
            "phone_number": user.phone_number,
            "email": user.email,
            "profile_picture": user.profile_picture,
            "role": auth_user.role,
        },
    }


@router.patch("/{user_id}", status_code=status.HTTP_200_OK)
def update_user_role(
    user_id: uuid.UUID,
    data: UpdateUserRoleModel,
    db: Session = Depends(get_db),
    ctx: TenantContext = Depends(admin_required),
):
    membership = (
        db.query(TenantMemberships)
        .filter(TenantMemberships.tenant_id == ctx.tenant_id, TenantMemberships.user_id == user_id)
        .first()
    )
    if not membership:
        raise HTTPException(status_code=404, detail="User not found in this workspace")

    user = db.query(Users).filter(Users.id == user_id).first()
    old_role = membership.role
    new_role = UserRole(data.role)

    if old_role == new_role:
        return {"message": "User role already set", "role": old_role.value}

    if old_role == UserRole.ADMIN and new_role != UserRole.ADMIN and membership.is_active:
        if _active_tenant_admin_count(db, ctx.tenant_id, exclude_user_id=user_id) == 0:
            raise HTTPException(status_code=409, detail="Cannot demote the last active workspace admin")

    membership.role = new_role
    record_audit_log(
        db,
        action="membership.role_change",
        resource_type="tenant_membership",
        resource_id=membership.id,
        tenant_id=ctx.tenant_id,
        actor_user_id=ctx.user_id,
        metadata={"user_id": str(user_id), "old_role": old_role.value, "new_role": new_role.value},
    )
    db.commit()

    return {
        "message": "User role updated successfully",
        "user": {
            "id": str(user_id),
            "name": user.name if user else "",
            "role": membership.role.value,
        },
    }


@router.patch("/{user_id}/change-password")
def admin_change_password(
    user_id: uuid.UUID,
    data: ChangePasswordModel,
    db: Session = Depends(get_db),
    ctx: TenantContext = Depends(admin_required),
):
    membership = (
        db.query(TenantMemberships)
        .filter(TenantMemberships.tenant_id == ctx.tenant_id, TenantMemberships.user_id == user_id)
        .first()
    )
    if not membership:
        raise HTTPException(status_code=404, detail="User not found in this workspace")

    user = db.query(Users).filter(Users.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    # Never allow a tenant admin to overwrite the global password of a user shared across tenants.
    other_memberships = (
        db.query(func.count(TenantMemberships.id))
        .filter(
            TenantMemberships.user_id == user_id,
            TenantMemberships.tenant_id != ctx.tenant_id,
            TenantMemberships.is_active.is_(True),
        )
        .scalar()
        or 0
    )
    if other_memberships > 0 or user.is_super_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cannot reset password for a multi-workspace or platform account from workspace settings",
        )

    user.password = hash_password(data.new_password)
    record_audit_log(
        db,
        action="user.password_reset_by_admin",
        resource_type="user",
        resource_id=user.id,
        tenant_id=ctx.tenant_id,
        actor_user_id=ctx.user_id,
    )
    db.commit()

    return {
        "message": "Password updated successfully",
        "user": {
            "id": str(user.id),
            "name": user.name,
            "phone_number": user.phone_number,
            "role": membership.role.value,
        },
    }


@router.delete("/{user_id}", status_code=status.HTTP_200_OK)
def delete_user(
    user_id: uuid.UUID,
    db: Session = Depends(get_db),
    ctx: TenantContext = Depends(admin_required),
):
    membership = (
        db.query(TenantMemberships)
        .filter(TenantMemberships.tenant_id == ctx.tenant_id, TenantMemberships.user_id == user_id)
        .first()
    )
    if not membership:
        raise HTTPException(status_code=404, detail="User not found in this workspace")

    if not membership.is_active:
        return {"message": "User already removed from this workspace"}

    if user_id == ctx.user_id:
        raise HTTPException(status_code=400, detail="Admin cannot remove themselves")

    if membership.role == UserRole.ADMIN:
        if _active_tenant_admin_count(db, ctx.tenant_id, exclude_user_id=user_id) == 0:
            raise HTTPException(status_code=409, detail="Cannot remove the last active workspace admin")

    user = db.query(Users).filter(Users.id == user_id).first()
    membership.is_active = False
    record_audit_log(
        db,
        action="membership.remove",
        resource_type="tenant_membership",
        resource_id=membership.id,
        tenant_id=ctx.tenant_id,
        actor_user_id=ctx.user_id,
        metadata={"user_id": str(user_id)},
    )
    db.commit()

    return {
        "message": "User removed from workspace successfully",
        "user": {
            "id": str(user_id),
            "name": user.name if user else "",
            "phone_number": user.phone_number if user else "",
            "role": membership.role.value,
        },
    }
