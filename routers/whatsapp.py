"""Shop WhatsApp: link the shop's number once (admin), then anyone sends bills from it.

The actual WhatsApp connection runs in the separate whatsapp/ service (on Render) (it must stay
online, which serverless hosting can't do). This router is the only thing that talks to it.
"""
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
from database.database_models import Users, WhatsAppMessages
from dependencies.auth import get_current_user
from dependencies.roles import admin_required
from routers.catalogue import CATALOGUE_FILE_NAME, catalogue_pdf_bytes, phone_digits
from routers.orders import _get_order_or_404, invoice_pdf_bytes
from settings import settings

logger = get_logger(__name__)

router = APIRouter(prefix="/whatsapp", tags=["whatsapp"])


class PairRequest(BaseModel):
    phone: str = Field(min_length=10, max_length=20)


class SendBillRequest(BaseModel):
    caption: Optional[str] = Field(default=None, max_length=1000)


def _configured() -> bool:
    return bool(settings.WA_GATEWAY_URL and settings.WA_GATEWAY_SECRET)


def _gateway(method: str, path: str, json: Optional[dict] = None, timeout: float = 20) -> dict:
    if not _configured():
        raise HTTPException(status_code=503, detail="WhatsApp service is not set up")
    try:
        resp = httpx.request(
            method,
            settings.WA_GATEWAY_URL.rstrip("/") + path,
            json=json,
            headers={"x-gateway-secret": settings.WA_GATEWAY_SECRET},
            timeout=timeout,
        )
    except httpx.HTTPError as e:
        logger.error(f"WhatsApp service unreachable: {e}")
        raise HTTPException(status_code=503, detail="WhatsApp service is not reachable")
    data = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
    if resp.status_code >= 400:
        raise HTTPException(status_code=resp.status_code, detail=data.get("detail") or "WhatsApp error")
    return data


@router.get("/status")
def wa_status(current_user=Depends(get_current_user)):
    """Everyone may read this: the order screen uses it to pick 'send from shop number'."""
    if not _configured():
        return {"configured": False, "state": "idle", "me": None, "qr": None}
    try:
        data = _gateway("GET", "/status", timeout=8)
    except HTTPException:
        return {"configured": True, "state": "offline", "me": None, "qr": None}
    is_admin = current_user.get("role") == "admin"
    return {
        "configured": True,
        "state": data.get("state"),
        "me": data.get("me"),
        # The QR links the shop's WhatsApp: only the owner may see it.
        "qr": data.get("qr") if is_admin else None,
    }


@router.post("/connect")
def wa_connect(_admin=Depends(admin_required)):
    return _gateway("POST", "/connect")


@router.post("/pair")
def wa_pair(payload: PairRequest, _admin=Depends(admin_required)):
    return _gateway("POST", "/pair", json={"phone": payload.phone}, timeout=30)


@router.post("/logout")
def wa_logout(_admin=Depends(admin_required)):
    return _gateway("POST", "/logout")


@router.post("/orders/{order_id}/send-bill", status_code=status.HTTP_201_CREATED)
def send_bill(
    order_id: uuid.UUID,
    payload: SendBillRequest,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    order = _get_order_or_404(db, order_id)
    if not order.customer_phone_number:
        raise HTTPException(status_code=422, detail="Customer has no phone number")

    sender = db.query(Users).filter(Users.id == current_user.get("sub")).first()
    log = WhatsAppMessages(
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
        result = _gateway("POST", "/send", json={
            "phone": order.customer_phone_number,
            "pdf_base64": base64.b64encode(pdf_bytes).decode("ascii"),
            "file_name": file_name,
            "caption": payload.caption,
        }, timeout=60)
    except HTTPException as e:
        log.status = "failed"
        log.error = str(e.detail)[:500]
        db.commit()
        raise

    log.status = "sent"
    log.wa_message_id = result.get("message_id")
    db.commit()
    logger.info(f"Bill for order {order.order_number} sent on WhatsApp by {log.sent_by_name}")
    return {
        "id": str(log.id),
        "status": log.status,
        "phone": log.phone,
        "sent_by_name": log.sent_by_name,
        "created_at": log.created_at.isoformat(),
    }


CATALOGUE_CAPTION = (
    "Namaste 🙏 Here is the Jalaram Khakhra catalogue: handmade, crispy khakhra "
    "made from wheat flour, in 15+ flavours.\n\n"
    "Reply here to ask today's rates or to order."
)
CATALOGUE_COOLDOWN = timedelta(minutes=10)


class SendCatalogueRequest(BaseModel):
    # One number per send, never a list: the shop number must never look like spam.
    phone: str = Field(min_length=10, max_length=20)


@router.post("/send-catalogue", status_code=status.HTTP_201_CREATED)
def send_catalogue(
    payload: SendCatalogueRequest,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    digits = phone_digits(payload.phone)
    if len(digits) == 10:
        digits = "91" + digits
    if not 11 <= len(digits) <= 15:
        raise HTTPException(status_code=422, detail="Enter a valid mobile number")

    recent = (
        db.query(WhatsAppMessages)
        .filter(
            WhatsAppMessages.kind == "catalogue",
            WhatsAppMessages.status != "failed",
            func.regexp_replace(WhatsAppMessages.phone, r"\D", "", "g") == digits,
            WhatsAppMessages.created_at >= datetime.now(timezone.utc) - CATALOGUE_COOLDOWN,
        )
        .first()
    )
    if recent:
        raise HTTPException(status_code=429, detail="Catalogue was just sent to this number. Try again in a few minutes.")

    sender = db.query(Users).filter(Users.id == current_user.get("sub")).first()
    log = WhatsAppMessages(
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
        pdf_bytes = catalogue_pdf_bytes(db)
        result = _gateway("POST", "/send", json={
            "phone": digits,
            "pdf_base64": base64.b64encode(pdf_bytes).decode("ascii"),
            "file_name": CATALOGUE_FILE_NAME,
            "caption": CATALOGUE_CAPTION,
        }, timeout=60)
    except HTTPException as e:
        log.status = "failed"
        log.error = str(e.detail)[:500]
        db.commit()
        raise

    log.status = "sent"
    log.wa_message_id = result.get("message_id")
    db.commit()
    logger.info(f"Catalogue sent on WhatsApp by {log.sent_by_name}")
    return {"id": str(log.id), "status": log.status, "phone": log.phone, "created_at": log.created_at.isoformat()}
