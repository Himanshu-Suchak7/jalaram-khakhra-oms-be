"""
Product catalogue PDF: every active product with its photo, name and a short line that
sells it. No prices and no stock: customers ask for today's rate on WhatsApp.

The PDF is made by the frontend renderer (same as bills) and cached in storage by a
fingerprint of its contents, so it is only re-made when a product, photo or the
business details change.
"""

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone

import requests
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from sqlalchemy import func
from sqlalchemy.orm import Session

from core.logger import get_logger
from database.database import get_db
from database.database_models import (
    BusinessSettings, OrderItems, Orders, OrderStatus, Products, WhatsAppMessages,
)
from dependencies.auth import get_current_user
from utils.pdf_generator import generate_catalogue_pdf_content
from utils.storage import check_invoice_exists, upload_pdf_bytes

logger = get_logger(__name__)

router = APIRouter(prefix="/catalogue", tags=["catalogue"])

CATALOGUE_FILE_NAME = "Jalaram-Khakhra-Catalogue.pdf"
CATALOGUE_TEMPLATE_VERSION = 1

# What is true about the khakhra (confirmed by the owner, 2026-12-07). Only shown for khakhra.
HIGHLIGHTS = ["Handmade", "Crispy", "Wheat flour", "15+ flavours"]

# Product types, matched on words in the name. Each section has its own honest lines:
# "wheat flour, roasted" is only ever said about khakhra.
SECTIONS = [
    ("khakhra", "Khakhra", ("khakhra", "khakra")),
    ("chakri", "Spring Chakri", ("chakri", "chakli")),
    ("mathiya", "Mathiya & Puri", ("mathiya", "mathia", "puri")),
    ("patra", "Patra", ("patra", "patrel")),
    ("chikki", "Candy Chikki", ("chikki",)),
]
OTHER_SECTION = ("other", "More snacks")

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
    "other": "A tasty snack from our kitchen.",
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
    """'CANDY CHIKKI TUTI FUTI' -> 'Candy Chikki Tuti Futi'; leaves normal names alone."""
    words = name.split()
    return " ".join(w.capitalize() if (w.isupper() and len(w) > 1) or w.islower() else w for w in words)


def split_size(name: str) -> tuple[str, str | None]:
    """'Spring chakri Cheese flavour 200gm' -> ('Spring chakri Cheese flavour', '200 gm')."""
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


def catalogue_data(db: Session) -> dict:
    business = db.query(BusinessSettings).first()
    if not business:
        raise HTTPException(status_code=404, detail="Business settings not found")

    products = db.query(Products).filter(Products.is_active.is_(True)).order_by(Products.product_name).all()
    if not products:
        raise HTTPException(status_code=422, detail="Add products first")

    since = datetime.now(timezone.utc) - timedelta(days=BESTSELLER_DAYS)
    top = (
        db.query(OrderItems.product_id, func.sum(OrderItems.quantity_kg).label("kg"))
        .join(Orders, Orders.id == OrderItems.order_id)
        .filter(Orders.order_status == OrderStatus.FULFILLED, Orders.created_at >= since)
        .group_by(OrderItems.product_id)
        .order_by(func.sum(OrderItems.quantity_kg).desc())
        .limit(BESTSELLER_COUNT)
        .all()
    )
    bestsellers = {row.product_id for row in top if row.kg and row.kg > 0}
    new_since = datetime.now(timezone.utc) - timedelta(days=NEW_DAYS)

    # One card per product, with pack sizes merged ("Cheese 200gm" + "Cheese 1kg").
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
        "business": {
            "name": business.business_name,
            "address": business.business_address,
            "phone": business.business_phone_number,
        },
        "highlights": HIGHLIGHTS,
        "sections": sections,
    }


def catalogue_pdf_bytes(db: Session) -> bytes:
    """The catalogue PDF, re-made only when its contents change."""
    data = catalogue_data(db)
    fingerprint = hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:10]
    storage_name = f"catalogue-{fingerprint}.pdf"

    existing_url = check_invoice_exists(storage_name, folder="catalogue")
    if existing_url:
        resp = requests.get(existing_url, timeout=20)
        if resp.ok and resp.content.startswith(b"%PDF"):
            return resp.content

    pdf_bytes = generate_catalogue_pdf_content(data)
    if not pdf_bytes:
        raise HTTPException(status_code=500, detail="Failed to make the catalogue PDF")
    try:
        upload_pdf_bytes(pdf_bytes, storage_name, folder="catalogue")
    except Exception as e:
        logger.error(f"Failed to save catalogue PDF: {e}")
    return pdf_bytes


def phone_digits(phone: str | None) -> str:
    return re.sub(r"\D", "", phone or "")


def catalogue_sends_for_phone(db: Session, phone: str | None, limit: int = 5) -> list[dict]:
    """Catalogues sent to this number (matched on the last 10 digits), newest first."""
    last10 = phone_digits(phone)[-10:]
    if len(last10) < 10:
        return []
    rows = (
        db.query(WhatsAppMessages)
        .filter(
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
def download_catalogue(db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    pdf_bytes = catalogue_pdf_bytes(db)
    return Response(content=pdf_bytes, media_type="application/pdf", headers={
        "Content-Disposition": f"attachment; filename={CATALOGUE_FILE_NAME}",
    })
