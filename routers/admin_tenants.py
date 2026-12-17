from __future__ import annotations

import re
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Request, UploadFile, status
from sqlalchemy import func
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile as StarletteUploadFile

from core.logger import get_logger
from database.database import clear_tenant_rls_context, get_db, set_tenant_rls_context
from database.database_models import (
    AuditLogs,
    BusinessSettings,
    ProductUnits,
    TenantMemberships,
    Tenants,
    TenantWhatsAppSessions,
    UserRole,
    Users,
)
from dependencies.auth import AuthenticatedUser
from dependencies.roles import super_admin_required
from schemas.pydantic_models import (
    TenantCreateModel,
    TenantMemberCreateModel,
    TenantMemberUpdateModel,
    TenantUpdateModel,
)
from utils.audit import record_audit_log
from utils.phone import normalize_phone
from utils.security import hash_password
from utils.storage import upload_image

logger = get_logger(__name__)
router = APIRouter(prefix="/admin/tenants", tags=["Super Admin - Tenants"])

ALLOWED_IMAGE_TYPES = {"image/png", "image/jpeg", "image/jpg", "image/webp"}


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    return (slug or "tenant")[:100]


def _unique_slug(db: Session, requested_slug: str) -> str:
    base = _slugify(requested_slug)
    candidate = base
    idx = 2
    while db.query(Tenants.id).filter(Tenants.slug == candidate).first():
        suffix = f"-{idx}"
        candidate = f"{base[:100 - len(suffix)]}{suffix}"
        idx += 1
    return candidate


def _extract_upload(field) -> UploadFile | None:
    if isinstance(field, (UploadFile, StarletteUploadFile)):
        return field
    return None


def _parse_bool(val, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in ("1", "true", "yes", "on")


def _tenant_summary_dict(
    tenant: Tenants,
    members_count: int = 0,
    wa_session: TenantWhatsAppSessions | None = None,
    has_business_settings: bool = False,
) -> dict:
    return {
        "id": str(tenant.id),
        "name": tenant.name,
        "slug": tenant.slug,
        "logo_url": tenant.logo_url,
        "is_active": bool(tenant.is_active),
        "whatsapp_enabled": bool(tenant.whatsapp_enabled),
        "members_count": int(members_count),
        "has_business_settings": bool(has_business_settings),
        "whatsapp_status": wa_session.status if wa_session else "idle",
        "whatsapp_phone": wa_session.phone_number if wa_session else None,
        "created_at": tenant.created_at.isoformat() if tenant.created_at else None,
        "updated_at": tenant.updated_at.isoformat() if tenant.updated_at else None,
    }


@router.get("/")
def list_tenants(
    db: Session = Depends(get_db),
    _super_admin: AuthenticatedUser = Depends(super_admin_required),
):
    tenants = db.query(Tenants).order_by(Tenants.created_at.desc()).all()
    if not tenants:
        return {"tenants": [], "total": 0}

    member_counts = dict(
        db.query(TenantMemberships.tenant_id, func.count(TenantMemberships.id))
        .filter(TenantMemberships.is_active.is_(True))
        .group_by(TenantMemberships.tenant_id)
        .all()
    )
    wa_sessions = {s.tenant_id: s for s in db.query(TenantWhatsAppSessions).all()}
    items = [
        _tenant_summary_dict(
            t,
            members_count=member_counts.get(t.id, 0),
            wa_session=wa_sessions.get(t.id),
        )
        for t in tenants
    ]
    return {"tenants": items, "total": len(items)}


@router.post("/", status_code=status.HTTP_201_CREATED)
async def create_tenant(
    request: Request,
    db: Session = Depends(get_db),
    super_admin: AuthenticatedUser = Depends(super_admin_required),
):
    content_type = request.headers.get("content-type", "")
    logo_upload: UploadFile | None = None
    if content_type.startswith("application/json"):
        raw = await request.json()
        payload = TenantCreateModel(**raw)
    else:
        form = await request.form()
        payload = TenantCreateModel(
            name=str(form.get("name") or ""),
            slug=(str(form.get("slug")).strip() if form.get("slug") else None),
            whatsapp_enabled=_parse_bool(form.get("whatsapp_enabled"), default=False),
            admin_name=(str(form.get("admin_name")).strip() if form.get("admin_name") else None),
            admin_phone_number=(str(form.get("admin_phone_number")).strip() if form.get("admin_phone_number") else None),
            admin_password=(str(form.get("admin_password")) if form.get("admin_password") else None),
        )
        logo_upload = _extract_upload(form.get("logo"))

    name = payload.name.strip()
    if payload.slug:
        slug = _slugify(payload.slug)
        if db.query(Tenants.id).filter(Tenants.slug == slug).first():
            raise HTTPException(status_code=400, detail="Tenant slug already exists")
    else:
        slug = _unique_slug(db, name)

    tenant = Tenants(
        name=name,
        slug=slug,
        is_active=True,
        whatsapp_enabled=bool(payload.whatsapp_enabled),
    )
    db.add(tenant)
    db.flush()

    if logo_upload:
        if logo_upload.content_type not in ALLOWED_IMAGE_TYPES:
            raise HTTPException(status_code=400, detail="Invalid logo image type. Allowed: png, jpg, jpeg, webp")
        tenant.logo_url = upload_image(logo_upload, folder="branding", tenant_id=tenant.id)

    wa_session = TenantWhatsAppSessions(
        tenant_id=tenant.id,
        session_key=f"tenant-{tenant.id}",
        status="idle",
    )
    db.add(wa_session)

    set_tenant_rls_context(db, tenant.id)
    db.add(ProductUnits(tenant_id=tenant.id, name="kg"))

    initial_admin_info = None
    if payload.admin_phone_number:
        phone = normalize_phone(payload.admin_phone_number)
        if not phone:
            raise HTTPException(status_code=422, detail="Valid admin phone number is required")
        user = db.query(Users).filter(Users.phone_number == phone).first()
        if not user:
            if not payload.admin_name or not payload.admin_password:
                raise HTTPException(
                    status_code=422,
                    detail="admin_name and admin_password are required for a new user",
                )
            user = Users(
                name=payload.admin_name.strip(),
                phone_number=phone,
                password=hash_password(payload.admin_password),
                is_active=True,
                is_super_admin=False,
                last_tenant_id=tenant.id,
            )
            db.add(user)
            db.flush()
        elif not user.is_active:
            user.is_active = True
        db.add(
            TenantMemberships(
                tenant_id=tenant.id,
                user_id=user.id,
                role=UserRole.ADMIN,
                is_active=True,
            )
        )
        initial_admin_info = {"user_id": str(user.id), "phone_number": user.phone_number, "name": user.name}

    record_audit_log(
        db,
        action="tenant.create",
        resource_type="tenant",
        resource_id=tenant.id,
        tenant_id=tenant.id,
        actor_user_id=super_admin.user_id,
        metadata={"name": tenant.name, "slug": tenant.slug, "initial_admin": initial_admin_info},
    )
    db.commit()
    clear_tenant_rls_context(db)
    db.refresh(tenant)

    logger.info("Tenant created | tenant_id=%s | slug=%s | by=%s", tenant.id, tenant.slug, super_admin.user_id)
    return {
        "message": "Tenant created successfully",
        "tenant": _tenant_summary_dict(
            tenant,
            members_count=1 if initial_admin_info else 0,
            wa_session=wa_session,
        ),
    }


@router.get("/audit-logs")
def get_platform_audit_logs(
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    tenant_id: uuid.UUID | None = Query(None),
    db: Session = Depends(get_db),
    _super_admin: AuthenticatedUser = Depends(super_admin_required),
):
    q = db.query(AuditLogs)
    if tenant_id:
        q = q.filter(AuditLogs.tenant_id == tenant_id)
    rows = q.order_by(AuditLogs.created_at.desc()).limit(limit).offset(offset).all()
    return {
        "logs": [
            {
                "id": str(r.id),
                "tenant_id": str(r.tenant_id) if r.tenant_id else None,
                "actor_user_id": str(r.actor_user_id) if r.actor_user_id else None,
                "action": r.action,
                "resource_type": r.resource_type,
                "resource_id": r.resource_id,
                "metadata": r.details,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in rows
        ],
        "count": len(rows),
    }


@router.get("/{tenant_id}")
def get_tenant(
    tenant_id: uuid.UUID,
    db: Session = Depends(get_db),
    _super_admin: AuthenticatedUser = Depends(super_admin_required),
):
    tenant = db.query(Tenants).filter(Tenants.id == tenant_id).first()
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found")

    members_count = (
        db.query(func.count(TenantMemberships.id))
        .filter(TenantMemberships.tenant_id == tenant.id, TenantMemberships.is_active.is_(True))
        .scalar()
        or 0
    )
    wa_session = db.query(TenantWhatsAppSessions).filter(TenantWhatsAppSessions.tenant_id == tenant.id).first()
    return {"tenant": _tenant_summary_dict(tenant, members_count=members_count, wa_session=wa_session)}


@router.patch("/{tenant_id}")
async def update_tenant(
    tenant_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    super_admin: AuthenticatedUser = Depends(super_admin_required),
):
    tenant = db.query(Tenants).filter(Tenants.id == tenant_id).first()
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found")

    content_type = request.headers.get("content-type", "")
    logo_upload: UploadFile | None = None
    if content_type.startswith("application/json"):
        raw = await request.json()
        payload = TenantUpdateModel(**raw)
    else:
        form = await request.form()
        payload = TenantUpdateModel(
            name=(str(form.get("name")).strip() if form.get("name") is not None else None),
            slug=(str(form.get("slug")).strip() if form.get("slug") is not None else None),
            is_active=(_parse_bool(form.get("is_active")) if form.get("is_active") is not None else None),
            whatsapp_enabled=(
                _parse_bool(form.get("whatsapp_enabled")) if form.get("whatsapp_enabled") is not None else None
            ),
        )
        logo_upload = _extract_upload(form.get("logo"))

    changes = {}
    if payload.name is not None:
        tenant.name = payload.name.strip()
        changes["name"] = tenant.name
    if payload.slug is not None:
        slug = _slugify(payload.slug)
        clash = db.query(Tenants.id).filter(Tenants.slug == slug, Tenants.id != tenant.id).first()
        if clash:
            raise HTTPException(status_code=400, detail="Tenant slug already exists")
        tenant.slug = slug
        changes["slug"] = slug
    if payload.is_active is not None:
        tenant.is_active = payload.is_active
        changes["is_active"] = payload.is_active
    if payload.whatsapp_enabled is not None:
        tenant.whatsapp_enabled = payload.whatsapp_enabled
        changes["whatsapp_enabled"] = payload.whatsapp_enabled
    if logo_upload:
        if logo_upload.content_type not in ALLOWED_IMAGE_TYPES:
            raise HTTPException(status_code=400, detail="Invalid logo image type")
        tenant.logo_url = upload_image(logo_upload, folder="branding", tenant_id=tenant.id)
        changes["logo_updated"] = True
        set_tenant_rls_context(db, tenant.id)
        biz = db.query(BusinessSettings).filter(BusinessSettings.tenant_id == tenant.id).first()
        if biz:
            biz.logo_url = tenant.logo_url

    if changes:
        action = "tenant.update"
        if payload.is_active is True:
            action = "tenant.activate"
        elif payload.is_active is False:
            action = "tenant.deactivate"
        record_audit_log(
            db,
            action=action,
            resource_type="tenant",
            resource_id=tenant.id,
            tenant_id=tenant.id,
            actor_user_id=super_admin.user_id,
            metadata=changes,
        )
    db.commit()
    clear_tenant_rls_context(db)
    db.refresh(tenant)

    members_count = (
        db.query(func.count(TenantMemberships.id))
        .filter(TenantMemberships.tenant_id == tenant.id, TenantMemberships.is_active.is_(True))
        .scalar()
        or 0
    )
    wa_session = db.query(TenantWhatsAppSessions).filter(TenantWhatsAppSessions.tenant_id == tenant.id).first()
    return {
        "message": "Tenant updated",
        "tenant": _tenant_summary_dict(tenant, members_count=members_count, wa_session=wa_session),
    }


@router.get("/{tenant_id}/members")
def list_tenant_members(
    tenant_id: uuid.UUID,
    db: Session = Depends(get_db),
    _super_admin: AuthenticatedUser = Depends(super_admin_required),
):
    tenant = db.query(Tenants).filter(Tenants.id == tenant_id).first()
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found")

    rows = (
        db.query(TenantMemberships, Users)
        .join(Users, Users.id == TenantMemberships.user_id)
        .filter(TenantMemberships.tenant_id == tenant_id)
        .order_by(TenantMemberships.created_at.asc())
        .all()
    )
    return {
        "members": [
            {
                "membership_id": str(m.id),
                "user_id": str(u.id),
                "name": u.name,
                "phone_number": u.phone_number,
                "email": u.email,
                "role": m.role.value,
                "is_active": bool(m.is_active and u.is_active),
                "membership_is_active": bool(m.is_active),
                "user_is_active": bool(u.is_active),
                "created_at": m.created_at.isoformat() if m.created_at else None,
            }
            for m, u in rows
        ]
    }


@router.post("/{tenant_id}/members", status_code=status.HTTP_201_CREATED)
def add_tenant_member(
    tenant_id: uuid.UUID,
    payload: TenantMemberCreateModel,
    db: Session = Depends(get_db),
    super_admin: AuthenticatedUser = Depends(super_admin_required),
):
    tenant = db.query(Tenants).filter(Tenants.id == tenant_id).first()
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found")

    phone = normalize_phone(payload.phone_number)
    if not phone:
        raise HTTPException(status_code=422, detail="Valid phone number is required")

    user = db.query(Users).filter(Users.phone_number == phone).first()
    created_new_user = False
    if not user:
        if not payload.name or not payload.password:
            raise HTTPException(
                status_code=422,
                detail="Name and password are required when creating a new user",
            )
        user = Users(
            name=payload.name.strip(),
            phone_number=phone,
            password=hash_password(payload.password),
            is_active=True,
            is_super_admin=False,
            last_tenant_id=tenant_id,
        )
        db.add(user)
        db.flush()
        created_new_user = True
    elif not user.is_active:
        user.is_active = True

    existing = (
        db.query(TenantMemberships)
        .filter(TenantMemberships.tenant_id == tenant_id, TenantMemberships.user_id == user.id)
        .first()
    )
    if existing:
        if existing.is_active:
            raise HTTPException(status_code=400, detail="User is already a member of this tenant")
        existing.is_active = True
        existing.role = UserRole(payload.role)
        membership = existing
    else:
        membership = TenantMemberships(
            tenant_id=tenant_id,
            user_id=user.id,
            role=UserRole(payload.role),
            is_active=True,
        )
        db.add(membership)
        db.flush()

    record_audit_log(
        db,
        action="membership.create",
        resource_type="tenant_membership",
        resource_id=membership.id,
        tenant_id=tenant_id,
        actor_user_id=super_admin.user_id,
        metadata={"user_id": str(user.id), "role": payload.role, "created_new_user": created_new_user},
    )
    db.commit()

    return {
        "message": "Member added successfully",
        "member": {
            "membership_id": str(membership.id),
            "user_id": str(user.id),
            "name": user.name,
            "phone_number": user.phone_number,
            "role": membership.role.value,
            "is_active": bool(membership.is_active and user.is_active),
            "user_is_active": bool(user.is_active),
        },
    }


def _active_admin_count(db: Session, tenant_id: uuid.UUID, exclude_user_id: uuid.UUID | None = None) -> int:
    q = db.query(func.count(TenantMemberships.id)).filter(
        TenantMemberships.tenant_id == tenant_id,
        TenantMemberships.is_active.is_(True),
        TenantMemberships.role == UserRole.ADMIN,
    )
    if exclude_user_id:
        q = q.filter(TenantMemberships.user_id != exclude_user_id)
    return int(q.scalar() or 0)


@router.patch("/{tenant_id}/members/{user_id}")
def update_tenant_member(
    tenant_id: uuid.UUID,
    user_id: uuid.UUID,
    payload: TenantMemberUpdateModel,
    db: Session = Depends(get_db),
    super_admin: AuthenticatedUser = Depends(super_admin_required),
):
    membership = (
        db.query(TenantMemberships)
        .filter(TenantMemberships.tenant_id == tenant_id, TenantMemberships.user_id == user_id)
        .first()
    )
    if not membership:
        raise HTTPException(status_code=404, detail="Membership not found")

    new_role = UserRole(payload.role) if payload.role is not None else membership.role
    new_active = payload.is_active if payload.is_active is not None else membership.is_active

    was_active_admin = membership.is_active and membership.role == UserRole.ADMIN
    will_be_active_admin = new_active and new_role == UserRole.ADMIN
    if was_active_admin and not will_be_active_admin and not payload.allow_last_admin:
        if _active_admin_count(db, tenant_id, exclude_user_id=user_id) == 0:
            raise HTTPException(
                status_code=409,
                detail="Cannot demote or deactivate the last active tenant admin without allow_last_admin=true",
            )

    membership.role = new_role
    membership.is_active = new_active
    user = db.query(Users).filter(Users.id == user_id).first()
    if new_active and user and not user.is_active:
        user.is_active = True
    record_audit_log(
        db,
        action="membership.update",
        resource_type="tenant_membership",
        resource_id=membership.id,
        tenant_id=tenant_id,
        actor_user_id=super_admin.user_id,
        metadata={"user_id": str(user_id), "role": new_role.value, "is_active": new_active},
    )
    db.commit()
    return {
        "message": "Membership updated",
        "member": {
            "membership_id": str(membership.id),
            "user_id": str(user_id),
            "role": membership.role.value,
            "is_active": bool(membership.is_active and (user.is_active if user else True)),
            "user_is_active": bool(user.is_active if user else True),
        },
    }


@router.delete("/{tenant_id}/members/{user_id}")
def remove_tenant_member(
    tenant_id: uuid.UUID,
    user_id: uuid.UUID,
    allow_last_admin: bool = Query(False),
    db: Session = Depends(get_db),
    super_admin: AuthenticatedUser = Depends(super_admin_required),
):
    membership = (
        db.query(TenantMemberships)
        .filter(TenantMemberships.tenant_id == tenant_id, TenantMemberships.user_id == user_id)
        .first()
    )
    if not membership:
        raise HTTPException(status_code=404, detail="Membership not found")

    if membership.is_active and membership.role == UserRole.ADMIN and not allow_last_admin:
        if _active_admin_count(db, tenant_id, exclude_user_id=user_id) == 0:
            raise HTTPException(
                status_code=409,
                detail="Cannot remove the last active tenant admin without allow_last_admin=true",
            )

    membership.is_active = False
    record_audit_log(
        db,
        action="membership.remove",
        resource_type="tenant_membership",
        resource_id=membership.id,
        tenant_id=tenant_id,
        actor_user_id=super_admin.user_id,
        metadata={"user_id": str(user_id)},
    )
    db.commit()
    return {"message": "Member removed from tenant"}
