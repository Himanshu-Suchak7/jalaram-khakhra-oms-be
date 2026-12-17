"""
Product catalogue PDF (tenant-scoped): every active product with its photo, name and tagline.
"""

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from sqlalchemy import func
from sqlalchemy.orm import Session

from core.logger import get_logger
from database.database import get_db
from database.database_models import (
    BusinessSettings,
    OrderItems,
    Orders,
    OrderStatus,
    Products,
    WhatsAppMessages,
)
from dependencies.auth import TenantContext, get_tenant_context
from utils.pdf_generator import generate_catalogue_pdf_content
from utils.storage import is_valid_pdf, read_cached_pdf, save_pdf

logger = get_logger(__name__)

router = APIRouter(prefix="/catalogue", tags=["catalogue"])

CATALOGUE_FILE_NAME = "Product-Catalogue.pdf"
CATALOGUE_TEMPLATE_VERSION = 2

HIGHLIGHTS = ["Handmade", "Quality", "Fresh"]

SECTIONS = [
    ("khakhra", "Khakhra", ("khakhra", "khakra")),
    ("chakri", "Spring Chakri", ("chakri", "chakli")),
    ("mathiya", "Mathiya & Puri", ("mathiya", "mathia", "puri")),
    ("patra", "Patra", ("patra", "patrel")),
    ("chikki", "Candy Chikki", ("chikki",)),
]
OTHER_SECTION = ("other", "Products")

KHAKHRA_LINES = [
    (("methi", "fenugreek"), "Fresh methi, rolled thin and roasted crisp. The everyday favourite."),
    (("jeera", "cumin"), "Toasted cumin in every bite. Simple, earthy and moreish."),
    (("ajwain", "ajmo", "carom"), "Light and easy on the stomach, with a warm hint of ajwain."),
    (("pani puri", "panipuri", "golgappa"), "Tangy, spicy pani puri flavour in a crunchy khakhra."),
    (("pav bhaji", "pavbhaji"), "All the buttery, spicy taste of Mumbai's pav bhaji."),
    (("chaat", "chat", "chatpata"), "Tangy and chatpata, it wakes up the taste buds."),
    (("mirchi", "chilli", "chili", "tikha", "teekha"), "For those who like it hot: fiery, crispy and addictive."),
    (("masala",), "A bold blend of spices, roasted till perfectly crisp."),
    (("garlic", "lasan", "lahsun"), "Roasted garlic, rich and savoury. Lovely with chai."),
    (("pudina", "mint", "phudino"), "Cool, fresh mint for a light and refreshing crunch."),
    (("tomato",), "Sweet and tangy tomato, roasted into a crispy treat."),
    (("bajra", "bajri"), "Wholesome bajri, roasted crisp: hearty and filling."),
    (("jowar", "juvar"), "Light jowar khakhra: crisp and wholesome."),
    (("plain", "sada", "saada"), "Pure and simple, roasted crisp. Perfect any time."),
]
KHAKHRA_DEFAULT = "Handmade from wheat flour and roasted till perfectly crisp."

CHAKRI_LINES = [
    (("cheese",), "Cheesy, savoury spirals. Crunchy and fun to munch."),
    (("peri peri", "peri-peri", "periperi"), "Zesty peri peri spice on a crunchy spiral."),
    (("schezwan", "sejwan", "szechuan"), "Spicy, tangy schezwan in every crunchy bite."),
    (("jalapeno", "jelopino", "jalepeno", "jalopino"), "A green jalapeño zing on a crunchy spiral."),
]
CHAKRI_DEFAULT = "Crunchy spring chakri, the perfect fun snack."

OTHER_DEFAULT = {
    "mathiya": "Crispy mathiya puri, a classic Gujarati tea-time snack.",
    "patra": "Classic Gujarati patra, spiced and full of flavour.",
    "other": "Quality item from our catalogue.",
}

BESTSELLER_DAYS = 90
BESTSELLER_COUNT = 3
NEW_DAYS = 30

SIZE_RE = re.compile(r"\s*\b(\d+(?:\.\d+)?)\s*(kg|kgs|gm|gms|g|gram|grams)\b\.?", re.I)


def _has(name: str, words) -> bool:
    return any(re.search(rf"(?<![a-z]){re.escape(w)}(?![a-z])", name) for w in words)


def section_of(name: str) -> tuple[str, str]:
    lowered = name.lower()
    for key, title, words in SECTIONS:
        if _has(lowered, words):
            return key, title
    return OTHER_SECTION


def tagline_for(name: str, section: str = None) -> str:
    lowered = name.lower()
    section = section or section_of(name)[0]
    if section == "khakhra":
        return next((line for words, line in KHAKHRA_LINES if _has(lowered, words)), KHAKHRA_DEFAULT)
    if section == "chakri":
        return next((line for words, line in CHAKRI_LINES if _has(lowered, words)), CHAKRI_DEFAULT)
    if section == "chikki":
        flavour = re.sub(r"\b(candy|chikki|flavour|flavor)\b", " ", lowered)
        flavour = " ".join(flavour.split())
        return f"Sweet candy chikki in {flavour} flavour. A treat kids love." if flavour else "Sweet candy chikki. A treat kids love."
    return OTHER_DEFAULT.get(section, OTHER_DEFAULT["other"])


def display_name(name: str) -> str:
    words = name.split()
    return " ".join(w.capitalize() if (w.isupper() and len(w) > 1) or w.islower() else w for w in words)


def split_size(name: str) -> tuple[str, str | None]:
    m = SIZE_RE.search(name)
    if not m:
        return name.strip(), None
    unit = m.group(2).lower()
    unit = "kg" if unit.startswith("kg") else "gm"
    base = (name[:m.start()] + name[m.end():]).strip(" -")
    return " ".join(base.split()), f"{m.group(1)} {unit}"


def _size_grams(size: str) -> float:
    n, unit = size.split()
    return float(n) * (1000 if unit == "kg" else 1)


def _catalogue_filename(business_name: str | None) -> str:
    slug = re.sub(r"[^A-Za-z0-9]+", "-", (business_name or "").strip()).strip("-")
    return f"{slug}-Catalogue.pdf" if slug else CATALOGUE_FILE_NAME


def catalogue_data(db: Session, tenant_id=None) -> dict:
    bq = db.query(BusinessSettings)
    pq = db.query(Products).filter(Products.is_active.is_(True))
    if tenant_id is not None:
        bq = bq.filter(BusinessSettings.tenant_id == tenant_id)
        pq = pq.filter(Products.tenant_id == tenant_id)

    business = bq.first()
    if not business:
        raise HTTPException(status_code=404, detail="Business settings not found")

    products = pq.order_by(Products.product_name).all()
    if not products:
        raise HTTPException(status_code=422, detail="Add products first")

    since = datetime.now(timezone.utc) - timedelta(days=BESTSELLER_DAYS)
    top_q = (
        db.query(OrderItems.product_id, func.sum(OrderItems.quantity_kg).label("kg"))
        .join(Orders, Orders.id == OrderItems.order_id)
        .filter(Orders.order_status == OrderStatus.FULFILLED, Orders.created_at >= since)
    )
    if tenant_id is not None:
        top_q = top_q.filter(Orders.tenant_id == tenant_id, OrderItems.tenant_id == tenant_id)
    top = (
        top_q.group_by(OrderItems.product_id)
        .order_by(func.sum(OrderItems.quantity_kg).desc())
        .limit(BESTSELLER_COUNT)
        .all()
    )
    bestsellers = {row.product_id for row in top if row.kg and row.kg > 0}
    new_since = datetime.now(timezone.utc) - timedelta(days=NEW_DAYS)

    cards: dict[str, dict] = {}
    for p in products:
        base, size = split_size(p.product_name)
        key = base.lower()
        card = cards.get(key)
        if not card:
            section, _title = section_of(base)
            card = cards[key] = {
                "name": display_name(base),
                "image": p.product_image,
                "tagline": tagline_for(base, section),
                "section": section,
                "sizes": [],
                "bestseller": False,
                "new": False,
            }
        if size and size not in card["sizes"]:
            card["sizes"].append(size)
        if not card["image"] and p.product_image:
            card["image"] = p.product_image
        card["bestseller"] |= p.id in bestsellers
        card["new"] |= bool(p.created_at and p.created_at >= new_since)

    sections = []
    for key, title in [(k, t) for k, t, _w in SECTIONS] + [OTHER_SECTION]:
        items = [c for c in cards.values() if c["section"] == key]
        if not items:
            continue
        items.sort(key=lambda c: (not c["bestseller"], c["name"].lower()))
        sections.append({
            "key": key,
            "title": title,
            "items": [{
                "name": c["name"],
                "image": c["image"],
                "tagline": c["tagline"],
                "sizes": sorted(c["sizes"], key=_size_grams),
                "badge": "Bestseller" if c["bestseller"] else ("New" if c["new"] else None),
            } for c in items],
        })

    return {
        "v": CATALOGUE_TEMPLATE_VERSION,
        "tenant_id": str(tenant_id) if tenant_id else None,
        "business": {
            "name": business.business_name,
            "address": business.business_address,
            "phone": business.business_phone_number,
            "logo_url": business.logo_url,
        },
        "highlights": HIGHLIGHTS,
        "sections": sections,
    }


def catalogue_pdf_bytes(db: Session, tenant_id=None) -> bytes:
    """The tenant's catalogue PDF, re-made only when its contents change."""
    data = catalogue_data(db, tenant_id) if tenant_id is not None else catalogue_data(db)
    fingerprint = hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:10]
    storage_name = f"catalogue-{fingerprint}.pdf"

    cached = read_cached_pdf(storage_name, folder="catalogue", tenant_id=tenant_id)
    if cached:
        return cached

    pdf_bytes = generate_catalogue_pdf_content(data)
    if not is_valid_pdf(pdf_bytes):
        raise HTTPException(status_code=500, detail="Failed to make the catalogue PDF")
    try:
        save_pdf(pdf_bytes, storage_name, folder="catalogue", tenant_id=tenant_id)
    except Exception as e:
        logger.error("Failed to save catalogue PDF: %s", e)
    return pdf_bytes


def phone_digits(phone: str | None) -> str:
    return re.sub(r"\D", "", phone or "")


def catalogue_sends_for_phone(db: Session, tenant_id, phone: str | None, limit: int = 5) -> list[dict]:
    """Catalogues sent to this number within the tenant, newest first."""
    last10 = phone_digits(phone)[-10:]
    if len(last10) < 10:
        return []
    rows = (
        db.query(WhatsAppMessages)
        .filter(
            WhatsAppMessages.tenant_id == tenant_id,
            WhatsAppMessages.kind == "catalogue",
            WhatsAppMessages.status.notin_(["sending", "failed"]),
            func.regexp_replace(WhatsAppMessages.phone, r"\D", "", "g").like(f"%{last10}"),
        )
        .order_by(WhatsAppMessages.created_at.desc())
        .limit(limit)
        .all()
    )
    return [
        {"at": r.created_at.isoformat(), "sent_by_name": r.sent_by_name, "status": r.status}
        for r in rows
    ]


@router.get("/pdf")
def download_catalogue(
    db: Session = Depends(get_db),
    current_user: TenantContext = Depends(get_tenant_context),
):
    business = db.query(BusinessSettings).filter(BusinessSettings.tenant_id == current_user.tenant_id).first()
    filename = _catalogue_filename(business.business_name if business else current_user.tenant_name)
    pdf_bytes = catalogue_pdf_bytes(db, current_user.tenant_id)
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )
