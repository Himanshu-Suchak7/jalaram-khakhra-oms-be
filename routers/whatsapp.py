"""Tenant-isolated WhatsApp router: every business links and sends from its own session."""

import base64
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from core.logger import get_logger
from database.database import get_db
from database.database_models import (
    BusinessSettings,
    TenantWhatsAppSessions,
    Users,
    WhatsAppMessages,
)
from dependencies.auth import TenantContext, get_tenant_context
from dependencies.roles import admin_required
from routers.catalogue import _catalogue_filename, catalogue_pdf_bytes, phone_digits
from routers.orders import _get_order_or_404, invoice_pdf_bytes
from settings import settings
from utils.audit import record_audit_log

logger = get_logger(__name__)

router = APIRouter(prefix="/whatsapp", tags=["whatsapp"])

CATALOGUE_COOLDOWN = timedelta(minutes=10)


class PairRequest(BaseModel):
    phone: str = Field(min_length=10, max_length=20)


class SendBillRequest(BaseModel):
    caption: Optional[str] = Field(default=None, max_length=1000)


class SendCatalogueRequest(BaseModel):
    phone: str = Field(min_length=10, max_length=20)


class SendDocumentRequest(BaseModel):
    phone: str = Field(min_length=10, max_length=20)
    pdf_base64: str = Field(min_length=10)
    file_name: str = Field(default="document.pdf", max_length=120)
    caption: Optional[str] = Field(default=None, max_length=1000)


def _configured() -> bool:
    return bool(settings.WA_GATEWAY_URL and settings.WA_GATEWAY_SECRET)


def _get_or_create_session(db: Session, tenant_id: uuid.UUID) -> TenantWhatsAppSessions:
    session_row = (
        db.query(TenantWhatsAppSessions)
        .filter(TenantWhatsAppSessions.tenant_id == tenant_id)
        .first()
    )
    if not session_row:
        session_row = TenantWhatsAppSessions(
            tenant_id=tenant_id,
            session_key=f"tenant-{tenant_id}",
            status="idle",
        )
        db.add(session_row)
        db.commit()
        db.refresh(session_row)
    return session_row


def _require_whatsapp_enabled(ctx: TenantContext) -> None:
    if not ctx.whatsapp_enabled:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="WhatsApp is disabled for this workspace",
        )


def _gateway(
    method: str,
    session_key: str,
    action_path: str,
    json: Optional[dict] = None,
    timeout: float = 20,
) -> dict:
    if not _configured():
        raise HTTPException(status_code=503, detail="WhatsApp service is not set up")
    url = f"{settings.WA_GATEWAY_URL.rstrip('/')}/sessions/{session_key}{action_path}"
    try:
        resp = httpx.request(
            method,
            url,
            json=json,
            headers={
                "x-gateway-secret": settings.WA_GATEWAY_SECRET,
                "x-session-key": session_key,
            },
            timeout=timeout,
        )
    except httpx.HTTPError as e:
        logger.error("WhatsApp service unreachable: %s", e)
        raise HTTPException(status_code=503, detail="WhatsApp service is not reachable")
    data = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
    if resp.status_code >= 400:
        raise HTTPException(status_code=resp.status_code, detail=data.get("detail") or "WhatsApp error")
    return data


@router.get("/status")
def wa_status(
    db: Session = Depends(get_db),
    current_user: TenantContext = Depends(get_tenant_context),
):
    session_row = _get_or_create_session(db, current_user.tenant_id)
    if not current_user.whatsapp_enabled or not _configured():
        return {
            "configured": False,
            "whatsapp_enabled": bool(current_user.whatsapp_enabled),
            "state": "idle",
            "me": None,
            "qr": None,
            "last_connected_at": session_row.last_connected_at.isoformat() if session_row.last_connected_at else None,
        }
    try:
        data = _gateway("GET", session_row.session_key, "/status", timeout=8)
    except HTTPException:
        return {
            "configured": True,
            "whatsapp_enabled": True,
            "state": "offline",
            "me": None,
            "qr": None,
            "last_connected_at": session_row.last_connected_at.isoformat() if session_row.last_connected_at else None,
        }
    is_admin = current_user.role == "admin"
    return {
        "configured": True,
        "whatsapp_enabled": True,
        "state": data.get("state"),
        "me": data.get("me"),
        "qr": data.get("qr") if is_admin else None,
        "error": data.get("error"),
        "last_connected_at": session_row.last_connected_at.isoformat() if session_row.last_connected_at else None,
    }


@router.get("/qr")
def wa_qr(
    db: Session = Depends(get_db),
    current_user: TenantContext = Depends(admin_required),
):
    _require_whatsapp_enabled(current_user)
    session_row = _get_or_create_session(db, current_user.tenant_id)
    return _gateway("GET", session_row.session_key, "/qr", timeout=8)


@router.post("/connect")
def wa_connect(
    db: Session = Depends(get_db),
    current_user: TenantContext = Depends(admin_required),
):
    _require_whatsapp_enabled(current_user)
    session_row = _get_or_create_session(db, current_user.tenant_id)
    res = _gateway("POST", session_row.session_key, "/connect")
    record_audit_log(
        db,
        action="whatsapp.connect",
        resource_type="tenant_whatsapp_session",
        resource_id=session_row.id,
        tenant_id=current_user.tenant_id,
        actor_user_id=current_user.user_id,
    )
    db.commit()
    return res


@router.post("/pair")
def wa_pair(
    payload: PairRequest,
    db: Session = Depends(get_db),
    current_user: TenantContext = Depends(admin_required),
):
    _require_whatsapp_enabled(current_user)
    session_row = _get_or_create_session(db, current_user.tenant_id)
    return _gateway("POST", session_row.session_key, "/pair", json={"phone": payload.phone}, timeout=30)


@router.post("/logout")
def wa_logout(
    db: Session = Depends(get_db),
    current_user: TenantContext = Depends(admin_required),
):
    _require_whatsapp_enabled(current_user)
    session_row = _get_or_create_session(db, current_user.tenant_id)
    res = _gateway("POST", session_row.session_key, "/logout")
    session_row.status = "logged_out"
    session_row.phone_number = None
    session_row.last_disconnected_at = datetime.now(timezone.utc)
    record_audit_log(
        db,
        action="whatsapp.logout",
        resource_type="tenant_whatsapp_session",
        resource_id=session_row.id,
        tenant_id=current_user.tenant_id,
        actor_user_id=current_user.user_id,
    )
    db.commit()
    return res


@router.post("/send", status_code=status.HTTP_201_CREATED)
def wa_send(
    payload: SendDocumentRequest,
    db: Session = Depends(get_db),
    current_user: TenantContext = Depends(get_tenant_context),
):
    _require_whatsapp_enabled(current_user)
    session_row = _get_or_create_session(db, current_user.tenant_id)
    return _gateway(
        "POST",
        session_row.session_key,
        "/send",
        json={
            "phone": payload.phone,
            "pdf_base64": payload.pdf_base64,
            "file_name": payload.file_name,
            "caption": payload.caption,
        },
        timeout=60,
    )


@router.post("/orders/{order_id}/send-bill", status_code=status.HTTP_201_CREATED)
def send_bill(
    order_id: uuid.UUID,
    payload: SendBillRequest,
    db: Session = Depends(get_db),
    current_user: TenantContext = Depends(get_tenant_context),
):
    _require_whatsapp_enabled(current_user)
    tenant_id = current_user.tenant_id
    order = _get_order_or_404(db, order_id, tenant_id=tenant_id)
    if not order.customer_phone_number:
        raise HTTPException(status_code=422, detail="Customer has no phone number")

    session_row = _get_or_create_session(db, tenant_id)
    sender = db.query(Users).filter(Users.id == current_user.get("sub")).first()
    log = WhatsAppMessages(
        tenant_id=tenant_id,
        order_id=order.id,
        phone=order.customer_phone_number,
        kind="bill",
        status="sending",
        sent_by=sender.id if sender else None,
        sent_by_name=sender.name if sender else None,
    )
    db.add(log)
    db.commit()

    try:
        pdf_bytes, file_name = invoice_pdf_bytes(db, order)
        result = _gateway(
            "POST",
            session_row.session_key,
            "/send",
            json={
                "phone": order.customer_phone_number,
                "pdf_base64": base64.b64encode(pdf_bytes).decode("ascii"),
                "file_name": file_name,
                "caption": payload.caption,
            },
            timeout=60,
        )
    except HTTPException as e:
        log.status = "failed"
        log.error = str(e.detail)[:500]
        db.commit()
        raise

    log.status = "sent"
    log.wa_message_id = result.get("message_id")
    db.commit()
    return {
        "id": str(log.id),
        "status": log.status,
        "phone": log.phone,
        "sent_by_name": log.sent_by_name,
        "created_at": log.created_at.isoformat(),
    }


@router.post("/send-catalogue", status_code=status.HTTP_201_CREATED)
def send_catalogue(
    payload: SendCatalogueRequest,
    db: Session = Depends(get_db),
    current_user: TenantContext = Depends(get_tenant_context),
):
    _require_whatsapp_enabled(current_user)
    tenant_id = current_user.tenant_id
    digits = phone_digits(payload.phone)
    if len(digits) == 10:
        digits = "91" + digits
    if not 11 <= len(digits) <= 15:
        raise HTTPException(status_code=422, detail="Enter a valid mobile number")

    recent = (
        db.query(WhatsAppMessages)
        .filter(
            WhatsAppMessages.tenant_id == tenant_id,
            WhatsAppMessages.kind == "catalogue",
            WhatsAppMessages.status != "failed",
            func.regexp_replace(WhatsAppMessages.phone, r"\D", "", "g") == digits,
            WhatsAppMessages.created_at >= datetime.now(timezone.utc) - CATALOGUE_COOLDOWN,
        )
        .first()
    )
    if recent:
        raise HTTPException(status_code=429, detail="Catalogue was just sent to this number. Try again in a few minutes.")

    session_row = _get_or_create_session(db, tenant_id)
    business = db.query(BusinessSettings).filter(BusinessSettings.tenant_id == tenant_id).first()
    biz_name = business.business_name if business else current_user.tenant_name
    caption = (
        f"Namaste 🙏 Here is the {biz_name} product catalogue.\n\n"
        "Reply here to ask today's rates or to order."
    )
    file_name = _catalogue_filename(biz_name)

    sender = db.query(Users).filter(Users.id == current_user.get("sub")).first()
    log = WhatsAppMessages(
        tenant_id=tenant_id,
        order_id=None,
        phone=digits,
        kind="catalogue",
        status="sending",
        sent_by=sender.id if sender else None,
        sent_by_name=sender.name if sender else None,
    )
    db.add(log)
    db.commit()

    try:
        pdf_bytes = catalogue_pdf_bytes(db, tenant_id)
        result = _gateway(
            "POST",
            session_row.session_key,
            "/send",
            json={
                "phone": digits,
                "pdf_base64": base64.b64encode(pdf_bytes).decode("ascii"),
                "file_name": file_name,
                "caption": caption,
            },
            timeout=60,
        )
    except HTTPException as e:
        log.status = "failed"
        log.error = str(e.detail)[:500]
        db.commit()
        raise

    log.status = "sent"
    log.wa_message_id = result.get("message_id")
    db.commit()
    return {"id": str(log.id), "status": log.status, "phone": log.phone, "created_at": log.created_at.isoformat()}
