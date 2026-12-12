import hashlib
import json
import uuid
from datetime import datetime, timezone
from decimal import Decimal

from fastapi import APIRouter, Query, Depends, HTTPException, status
from fastapi.responses import Response
from sqlalchemy import func, or_
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Session

from core.logger import get_logger
from database.database import get_db
from database.database_models import (
    Orders, Customers, OrderItems, OrderPayments, BusinessSettings, Products,
    InventoryTransactions, InventoryActions, OrderStatus, PaymentStatus, WhatsAppMessages,
)
from dependencies.auth import get_current_user
from dependencies.roles import admin_required
from schemas.pydantic_models import OrdersListResponse, InvoiceResponse, CreateOrderRequest, RecordPaymentRequest
from utils.generate_order_number import generate_order_number
from utils.generate_invoice_number import generate_invoice_number
from utils.pdf_generator import generate_invoice_pdf_content
from utils.storage import is_valid_pdf, read_cached_pdf, save_pdf
from utils.money import money
from utils.timezone import IST

logger = get_logger(__name__)

router = APIRouter(prefix='/orders', tags=["orders"])

ZERO = Decimal("0.00")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _dec(value) -> Decimal:
    return Decimal(str(value or 0))


def _payment_status_for(total, paid) -> PaymentStatus:
    total, paid = _dec(total), _dec(paid)
    if paid <= 0:
        return PaymentStatus.UNPAID
    if paid >= total:
        return PaymentStatus.PAID
    return PaymentStatus.PARTIAL


def _sync_payment_totals(db: Session, order: Orders) -> None:
    """Recompute orders.amount_paid + payment_status from the payments ledger."""
    paid = (
        db.query(func.coalesce(func.sum(OrderPayments.amount), 0))
        .filter(OrderPayments.order_id == order.id)
        .scalar()
    )
    order.amount_paid = money(_dec(paid))
    order.payment_status = _payment_status_for(order.total, order.amount_paid)


def _balance(order) -> Decimal:
    if order.order_status == OrderStatus.CANCELLED:
        return ZERO
    return max(ZERO, money(_dec(order.total) - _dec(order.amount_paid)))


def _get_order_or_404(db: Session, order_id) -> Orders:
    order = db.query(Orders).filter(Orders.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    return order


def _load_products_for_items(db: Session, items: list) -> dict[str, Products]:
    product_ids = list({i.product_id for i in items})
    if not product_ids:
        return {}
    products = db.query(Products).filter(Products.id.in_(product_ids)).all()
    return {str(p.id): p for p in products}


def _validate_cost_prices(items: list, products_by_id: dict[str, Products]) -> None:
    missing = []
    for item in items:
        product = products_by_id.get(str(item.product_id))
        if not product:
            raise HTTPException(status_code=400, detail=f"Product {item.product_id} not found")
        if product.cost_price_per_kg is None:
            missing.append({"product_id": str(product.id), "product_name": product.product_name})

    if missing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "MISSING_COST_PRICE",
                "message": "Cost price is required for all items before creating/updating an order.",
                "missing_products": missing,
            },
        )


def _rates(db: Session) -> tuple[Decimal, Decimal]:
    business = db.query(BusinessSettings).first()
    tax_rate = (_dec(business.tax_rate) / Decimal("100")) if business else ZERO
    shipping_rate = (_dec(business.shipping_rate) / Decimal("100")) if business else ZERO
    return tax_rate, shipping_rate


def _build_items(db: Session, items: list) -> tuple[list[dict], Decimal]:
    products_by_id = _load_products_for_items(db, items)
    _validate_cost_prices(items, products_by_id)

    subtotal = ZERO
    rows = []
    for item in items:
        product = products_by_id[str(item.product_id)]
        cost_price = _dec(product.cost_price_per_kg)
        line_total = money(item.quantity_kg * item.price_per_kg)
        profit = money((item.price_per_kg - cost_price) * item.quantity_kg)
        subtotal = money(subtotal + line_total)
        rows.append({
            "product_id": item.product_id,
            "quantity_kg": item.quantity_kg,
            "price_per_kg": item.price_per_kg,
            "cost_price_per_kg": cost_price,
            "line_total": line_total,
            "profit": profit,
            "unit": product.unit or "kg",
        })
    return rows, subtotal


def _payments_payload(db: Session, order_id) -> list[dict]:
    rows = (
        db.query(OrderPayments)
        .filter(OrderPayments.order_id == order_id)
        .order_by(OrderPayments.created_at.asc())
        .all()
    )
    return [
        {
            "id": str(p.id),
            "amount": float(p.amount),
            "note": p.note,
            "created_at": p.created_at.isoformat(),
        }
        for p in rows
    ]


def _whatsapp_payload(db: Session, order_id) -> list[dict]:
    # Savepoint: if the whatsapp_messages migration hasn't run yet, the order screen still works.
    try:
        with db.begin_nested():
            rows = (
                db.query(WhatsAppMessages)
                .filter(WhatsAppMessages.order_id == order_id)
                .order_by(WhatsAppMessages.created_at.desc())
                .limit(10)
                .all()
            )
    except ProgrammingError:
        logger.warning("whatsapp_messages table missing: run `alembic upgrade head`")
        return []
    return [
        {
            "id": str(m.id),
            "status": m.status,
            "phone": m.phone,
            "sent_by_name": m.sent_by_name,
            "error": m.error,
            "created_at": m.created_at.isoformat(),
        }
        for m in rows
    ]


def _money_summary(order: Orders) -> dict:
    return {
        "order_id": str(order.id),
        "total": float(order.total),
        "amount_paid": float(order.amount_paid or 0),
        "balance_due": float(_balance(order)),
        "payment_status": order.payment_status.name,
        "order_status": order.order_status.name,
    }


# ---------------------------------------------------------------------------
# Read
# ---------------------------------------------------------------------------

@router.get('/', response_model=OrdersListResponse)
def get_orders(
    search: str = Query(None),
    status: str = Query(None),
    payment_status: str = Query(None),
    customer_id: uuid.UUID = Query(None),
    due: bool = Query(False, description="Only orders with money still to collect"),
    limit: int = Query(200, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    logger.info("Fetching orders list")

    try:
        items_count = (
            db.query(OrderItems.order_id, func.count(OrderItems.id).label("n"))
            .group_by(OrderItems.order_id)
            .subquery()
        )
        query = (
            db.query(
                Orders.id,
                Orders.order_number,
                Orders.customer_id,
                Orders.customer_name,
                Orders.customer_phone_number,
                Orders.order_status,
                Orders.payment_status,
                Orders.created_at,
                Orders.total,
                Orders.amount_paid,
                func.coalesce(items_count.c.n, 0).label("items_count"),
            )
            .outerjoin(items_count, items_count.c.order_id == Orders.id)
        )

        if search:
            query = query.filter(
                or_(
                    Orders.order_number.ilike(f"%{search}%"),
                    Orders.customer_name.ilike(f"%{search}%"),
                    Orders.customer_phone_number.ilike(f"%{search}%"),
                )
            )
        if status:
            query = query.filter(Orders.order_status == status.upper())
        if payment_status:
            query = query.filter(Orders.payment_status == payment_status.upper())
        if customer_id:
            query = query.filter(Orders.customer_id == customer_id)
        if due:
            query = query.filter(
                Orders.order_status != OrderStatus.CANCELLED,
                Orders.payment_status != PaymentStatus.PAID,
            )

        results = query.order_by(Orders.created_at.desc()).limit(limit).offset(offset).all()

        data = []
        for r in results:
            total = _dec(r.total)
            paid = _dec(r.amount_paid)
            balance = ZERO if r.order_status == OrderStatus.CANCELLED else max(ZERO, total - paid)
            data.append({
                "id": str(r.id),
                "order_number": r.order_number,
                "customer_id": str(r.customer_id),
                "customer_name": r.customer_name,
                "customer_phone_number": r.customer_phone_number,
                "total_amount": round(float(total), 2),
                "amount_paid": round(float(paid), 2),
                "balance_due": round(float(balance), 2),
                "items_count": int(r.items_count or 0),
                "order_status": r.order_status.name,
                "payment_status": r.payment_status.name,
                "created_at": r.created_at.isoformat(),
            })

        logger.info(f"Orders fetched successfully | count={len(data)}")
        return {"message": "Orders fetched successfully", "count": len(data), "data": data}

    except Exception:
        logger.error("Error fetching orders", exc_info=True)
        raise


def _bill_static(db: Session, order: Orders) -> dict:
    """Everything printed on a bill that must not change once it is issued."""
    business = db.query(BusinessSettings).first()
    if not business:
        raise HTTPException(status_code=404, detail="Business settings not found")

    items = db.query(OrderItems, Products.product_name).join(
        Products, Products.id == OrderItems.product_id
    ).filter(OrderItems.order_id == order.id).all()
    customer = db.query(Customers).filter(Customers.id == order.customer_id).first()

    subtotal = _dec(order.subtotal)
    # The order's saved total is the truth (it was worked out with the rates of that day).
    grand_total = money(_dec(order.total))
    tax = min(money(subtotal * _dec(business.tax_rate) / Decimal("100")), max(ZERO, grand_total - subtotal))
    shipping = max(ZERO, money(grand_total - subtotal - tax))

    return {
        "business": {
            "name": business.business_name,
            "address": business.business_address,
            "phone": business.business_phone_number,
            "gstin": business.gst_number,
            "upi_id": business.upi_id,
            "upi_qr_image": business.upi_qr_image,
            "tax_rate": float(business.tax_rate),
            "shipping_rate": float(business.shipping_rate),
        },
        "bill_to": {
            "name": order.customer_name,
            "phone": order.customer_phone_number,
            "address": customer.customer_address if customer else None,
            "city": customer.customer_city if customer else None,
        },
        "items": [
            {
                "product_name": item.product_name,
                "quantity_kg": float(item.OrderItems.quantity_kg),
                "price_per_kg": float(item.OrderItems.price_per_kg),
                "line_total": float(item.OrderItems.line_total),
                "unit": item.OrderItems.unit,
            }
            for item in items
        ],
        "summary": {
            "subtotal": float(subtotal),
            "tax": float(tax),
            "shipping": float(shipping),
            "grand_total": float(grand_total),
            "tax_rate": float(business.tax_rate),
            "shipping_rate": float(business.shipping_rate),
        },
    }


def _issue_invoice(db: Session, order: Orders) -> None:
    """Give a delivered order its bill number and freeze the bill (once)."""
    if not order.invoice_number:
        order.invoice_number = generate_invoice_number(db)
    if not order.invoiced_at:
        order.invoiced_at = datetime.now(timezone.utc)
    if not order.invoice_snapshot:
        order.invoice_snapshot = _bill_static(db, order)


def _invoice_data(db: Session, order: Orders) -> dict:
    """
    Delivered order -> the frozen bill (number, date, items, business, rates from the day
    it was issued); only "Paid / Balance due" and notes are live.
    Pending / cancelled order -> an "Order summary" with live details and no bill number.
    """
    issued = order.order_status == OrderStatus.FULFILLED
    if issued and not (order.invoice_snapshot and order.invoice_number and order.invoiced_at):
        # Orders delivered before bills were frozen: freeze them the first time they're opened.
        _issue_invoice(db, order)
        db.commit()

    static = order.invoice_snapshot if issued else _bill_static(db, order)
    grand_total = _dec(static["summary"]["grand_total"])
    amount_paid = money(_dec(order.amount_paid))
    balance_due = ZERO if order.order_status == OrderStatus.CANCELLED else max(ZERO, money(grand_total - amount_paid))
    date_source = order.invoiced_at if issued else order.created_at

    return {
        "document": "invoice" if issued else "summary",
        "invoice_number": order.invoice_number if issued else None,
        "order_number": order.order_number,
        "invoice_date": date_source.astimezone(IST).strftime("%Y-%m-%d"),
        "business": static["business"],
        "bill_to": static["bill_to"],
        "items": static["items"],
        "summary": {
            **static["summary"],
            "amount_paid": float(amount_paid),
            "balance_due": float(balance_due),
        },
        "notes": order.notes or "Thank You for your Business!",
    }


@router.get('/{order_id}/invoice', response_model=InvoiceResponse)
def get_invoice(order_id: uuid.UUID, db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    logger.info(f"Generating invoice data for order {order_id}")
    return _invoice_data(db, _get_order_or_404(db, order_id))


@router.get('/{order_id}')
def get_order(order_id: uuid.UUID, db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    logger.info(f"Fetching order details for {order_id}")
    order = _get_order_or_404(db, order_id)

    items = db.query(OrderItems, Products.product_name, Products.product_image).join(
        Products, Products.id == OrderItems.product_id
    ).filter(OrderItems.order_id == order_id).all()

    is_admin = current_user.get("role") == "admin"
    customer = db.query(Customers).filter(Customers.id == order.customer_id).first()

    return {
        "order": order,
        "customer": {
            "id": str(order.customer_id),
            "name": order.customer_name,
            "phone": order.customer_phone_number,
            "address": customer.customer_address if customer else None,
            "city": customer.customer_city if customer else None,
        },
        "money": _money_summary(order),
        "payments": _payments_payload(db, order.id),
        "whatsapp": _whatsapp_payload(db, order.id),
        "items": [
            {
                "product_id": str(item.OrderItems.product_id),
                "product_name": item.product_name,
                "image": item.product_image,
                "quantity_kg": float(item.OrderItems.quantity_kg),
                "price_per_kg": float(item.OrderItems.price_per_kg),
                "cost_price_per_kg": float(item.OrderItems.cost_price_per_kg)
                if (is_admin and item.OrderItems.cost_price_per_kg is not None) else None,
                "line_total": float(item.OrderItems.line_total),
                "profit": float(item.OrderItems.profit)
                if (is_admin and item.OrderItems.profit is not None) else None,
                "unit": item.OrderItems.unit,
            }
            for item in items
        ],
    }


# ---------------------------------------------------------------------------
# Create / update / delete
# ---------------------------------------------------------------------------

@router.post('/', status_code=status.HTTP_201_CREATED)
def create_order(payload: CreateOrderRequest, db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    logger.info(f"Creating new order for customer {payload.customer_name}")

    if not payload.items:
        raise HTTPException(status_code=400, detail="Add at least one product")

    try:
        order_num = generate_order_number(db)
        order_items_data, subtotal = _build_items(db, payload.items)

        tax_rate, shipping_rate = _rates(db)
        tax = money(subtotal * tax_rate)
        shipping = money(subtotal * shipping_rate)
        total = money(subtotal + tax + shipping)

        new_order = Orders(
            order_number=order_num,
            customer_id=payload.customer_id,
            customer_name=payload.customer_name,
            customer_phone_number=payload.customer_phone_number,
            order_status=OrderStatus.PENDING,
            payment_status=PaymentStatus.UNPAID,
            subtotal=subtotal,
            total=total,
            amount_paid=ZERO,
            notes=payload.notes,
        )
        db.add(new_order)
        db.flush()

        for item_data in order_items_data:
            db.add(OrderItems(order_id=new_order.id, **item_data))

        db.commit()
        db.refresh(new_order)

        logger.info(f"Order created successfully | order_number={order_num}")
        return {"message": "Order created successfully", "order_id": str(new_order.id), "order_number": order_num}

    except Exception:
        db.rollback()
        logger.error("Error creating order", exc_info=True)
        raise


@router.patch('/{order_id}', response_model=dict)
def update_order(order_id: uuid.UUID, payload: CreateOrderRequest, db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    logger.info(f"Updating order {order_id}")
    order = _get_order_or_404(db, order_id)

    try:
        def _items_match(existing_items: list[OrderItems], incoming_items: list) -> bool:
            def norm(rows):
                return sorted(
                    [(str(i.product_id), _dec(i.quantity_kg), _dec(i.price_per_kg)) for i in rows],
                    key=lambda x: x[0],
                )
            return norm(existing_items) == norm(incoming_items)

        has_payments = _dec(order.amount_paid) > 0

        # full: everything editable. limited: items/customer locked (money already taken).
        # notes_only: delivered (bill issued). none: cancelled.
        edit_mode = "full"
        if order.order_status == OrderStatus.CANCELLED:
            edit_mode = "none"
        elif order.order_status == OrderStatus.FULFILLED:
            edit_mode = "notes_only"   # the bill is issued and frozen
        elif has_payments:
            edit_mode = "limited"

        if edit_mode == "none":
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Cancelled orders cannot be edited")

        existing_items = db.query(OrderItems).filter(OrderItems.order_id == order.id).all()

        if edit_mode in ("limited", "notes_only"):
            if str(payload.customer_id) != str(order.customer_id):
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Customer cannot be changed for this order")
            if not _items_match(existing_items, payload.items):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Items can't be changed after delivery or after money is received",
                )
            if edit_mode == "notes_only":
                if payload.customer_name != order.customer_name or payload.customer_phone_number != order.customer_phone_number:
                    raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Only notes can be edited for this order")
            else:
                order.customer_name = payload.customer_name
                order.customer_phone_number = payload.customer_phone_number
            order.notes = payload.notes

            db.commit()
            logger.info(f"Order {order.order_number} updated successfully | mode={edit_mode}")
            return {"message": "Order updated successfully"}

        if not payload.items:
            raise HTTPException(status_code=400, detail="Add at least one product")

        order.customer_id = payload.customer_id
        order.customer_name = payload.customer_name
        order.customer_phone_number = payload.customer_phone_number
        order.notes = payload.notes

        order_items_data, subtotal = _build_items(db, payload.items)
        db.query(OrderItems).filter(OrderItems.order_id == order.id).delete()
        for item_data in order_items_data:
            db.add(OrderItems(order_id=order.id, **item_data))

        tax_rate, shipping_rate = _rates(db)
        tax = money(subtotal * tax_rate)
        shipping = money(subtotal * shipping_rate)
        order.subtotal = subtotal
        order.total = money(subtotal + tax + shipping)
        order.payment_status = _payment_status_for(order.total, order.amount_paid)

        db.commit()
        logger.info(f"Order {order.order_number} updated successfully")
        return {"message": "Order updated successfully"}

    except Exception:
        db.rollback()
        logger.error("Error updating order", exc_info=True)
        raise


@router.delete('/{order_id}', status_code=status.HTTP_204_NO_CONTENT)
def delete_order(order_id: uuid.UUID, db: Session = Depends(get_db), current_user=Depends(admin_required)):
    logger.info(f"Deleting order {order_id}")
    order = _get_order_or_404(db, order_id)

    try:
        db.query(OrderPayments).filter(OrderPayments.order_id == order.id).delete()
        db.query(OrderItems).filter(OrderItems.order_id == order.id).delete()
        db.delete(order)
        db.commit()
        return None
    except Exception:
        db.rollback()
        logger.error("Error deleting order", exc_info=True)
        raise


# ---------------------------------------------------------------------------
# Status + payments
# ---------------------------------------------------------------------------

@router.patch("/{order_id}/status/", response_model=dict)
def update_order_status(order_id: uuid.UUID, payload: dict, db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    order = _get_order_or_404(db, order_id)

    new_status_str = payload.get("status")
    try:
        new_status = OrderStatus[new_status_str.upper()]
    except (KeyError, AttributeError):
        raise HTTPException(status_code=400, detail=f"Invalid status: {new_status_str}")

    if order.order_status == new_status:
        return {"message": "Status is already set to this value", "status": order.order_status.name}

    # Lock final states (no undo flows implemented)
    if order.order_status in (OrderStatus.CANCELLED, OrderStatus.FULFILLED):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Order status is locked ({order.order_status.value})"
        )

    if new_status == OrderStatus.CANCELLED and _dec(order.amount_paid) > 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Money was received for this order. Remove the payment first, then cancel.",
        )

    if new_status == OrderStatus.FULFILLED:
        _issue_invoice(db, order)

        order_items = db.query(OrderItems).filter(OrderItems.order_id == order.id).all()
        for item in order_items:
            db.add(InventoryTransactions(
                product_id=item.product_id,
                action=InventoryActions.DEDUCT,
                quantity_kg=item.quantity_kg,
                notes=f"Deducted for Order {order.order_number}"
            ))

    order.order_status = new_status
    db.commit()
    logger.info(f"Order {order.order_number} status updated to {order.order_status}")
    return {"message": "Status updated successfully", "status": order.order_status.name}


@router.post("/{order_id}/payments", status_code=status.HTTP_201_CREATED)
def record_payment(
    order_id: uuid.UUID,
    payload: RecordPaymentRequest,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """Money received for an order (cash/UPI). Updates amount paid and payment status."""
    order = _get_order_or_404(db, order_id)

    if order.order_status == OrderStatus.CANCELLED:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This order is cancelled")

    amount = money(_dec(payload.amount))
    balance = _balance(order)
    if balance <= 0:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This order is already fully paid")
    if amount > balance:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Only ₹{balance} is due on this order",
        )

    try:
        received_by = None
        try:
            received_by = uuid.UUID(str(current_user.get("sub")))
        except (TypeError, ValueError):
            pass

        db.add(OrderPayments(order_id=order.id, amount=amount, note=payload.note, received_by=received_by))
        db.flush()
        _sync_payment_totals(db, order)
        db.commit()
        db.refresh(order)
        logger.info(f"Payment recorded | order={order.order_number} | amount={amount}")
        return {"message": "Payment recorded", **_money_summary(order), "payments": _payments_payload(db, order.id)}
    except Exception:
        db.rollback()
        logger.error("Error recording payment", exc_info=True)
        raise


@router.delete("/{order_id}/payments/{payment_id}", response_model=dict)
def delete_payment(
    order_id: uuid.UUID,
    payment_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user=Depends(admin_required),
):
    """Admin: undo a payment entered by mistake."""
    order = _get_order_or_404(db, order_id)
    payment = (
        db.query(OrderPayments)
        .filter(OrderPayments.id == payment_id, OrderPayments.order_id == order.id)
        .first()
    )
    if not payment:
        raise HTTPException(status_code=404, detail="Payment not found")

    try:
        db.delete(payment)
        db.flush()
        _sync_payment_totals(db, order)
        db.commit()
        db.refresh(order)
        logger.warning(f"Payment deleted | order={order.order_number} | payment={payment_id} | by={current_user.get('sub')}")
        return {"message": "Payment removed", **_money_summary(order), "payments": _payments_payload(db, order.id)}
    except Exception:
        db.rollback()
        logger.error("Error deleting payment", exc_info=True)
        raise


@router.patch("/{order_id}/payment-status/", response_model=dict)
def update_payment_status(order_id: uuid.UUID, payload: dict, db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    """
    Kept for older app versions. "PAID" records a payment for the full balance.
    Partial amounts must use POST /orders/{id}/payments.
    """
    order = _get_order_or_404(db, order_id)
    new_status_str = str(payload.get("status") or "").upper()

    if new_status_str != "PAID":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Record the amount received instead (POST /orders/{id}/payments)",
        )
    balance = _balance(order)
    if balance <= 0:
        return {"message": "Payment status is already set to this value", "status": order.payment_status.name}
    return record_payment(order_id, RecordPaymentRequest(amount=balance), db, current_user)


def invoice_pdf_bytes(db: Session, order: Orders) -> tuple[bytes, str]:
    """The bill PDF for an order (cached in storage per invoice contents) + its file name."""
    invoice_data = _invoice_data(db, order)
    doc_name = invoice_data["invoice_number"] or order.order_number

    # The stored file name includes a fingerprint of the invoice contents, so a PDF made
    # before an edit or a payment is never served again for the changed invoice.
    fingerprint = hashlib.sha256(
        json.dumps(invoice_data, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()[:10]
    download_filename = f"{doc_name}.pdf"
    storage_filename = f"{doc_name}-{fingerprint}.pdf"

    cached = read_cached_pdf(storage_filename, folder="invoices")
    if cached:
        logger.info(f"Found existing PDF in storage: invoices/{storage_filename}")
        return cached, download_filename

    pdf_bytes = generate_invoice_pdf_content(invoice_data)
    if not is_valid_pdf(pdf_bytes):
        raise HTTPException(status_code=500, detail="Failed to generate PDF")

    try:
        stored_path = save_pdf(pdf_bytes, storage_filename, folder="invoices")
        logger.info(f"New PDF generated and cached: {stored_path}")
    except Exception as e:
        logger.error(f"Failed to upload PDF: {str(e)}")

    return pdf_bytes, download_filename


@router.get('/{order_id}/invoice.pdf')
def download_invoice(order_id: uuid.UUID, db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    logger.info(f"PDF download requested for order {order_id}")
    order = _get_order_or_404(db, order_id)
    pdf_bytes, download_filename = invoice_pdf_bytes(db, order)
    return Response(content=pdf_bytes, media_type="application/pdf", headers={
        "Content-Disposition": f"attachment; filename={download_filename}"
    })
