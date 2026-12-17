import hashlib
import json
import uuid
from datetime import datetime, timezone
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import Response
from sqlalchemy import func, or_
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Session

from core.logger import get_logger
from database.database import get_db
from database.database_models import (
    BusinessSettings,
    Customers,
    InventoryActions,
    InventoryTransactions,
    OrderDeliveries,
    OrderDeliveryItems,
    OrderItems,
    OrderPayments,
    Orders,
    OrderStatus,
    PaymentStatus,
    Products,
    Users,
    WhatsAppMessages,
)
from dependencies.auth import TenantContext, get_tenant_context
from dependencies.roles import admin_required
from schemas.pydantic_models import (
    CreateOrderRequest,
    InvoiceResponse,
    OrdersListResponse,
    RecordDeliveryRequest,
    RecordPaymentRequest,
)
from utils.generate_invoice_number import generate_invoice_number
from utils.generate_order_number import generate_order_number
from utils.money import money
from utils.pdf_generator import generate_invoice_pdf_content
from utils.storage import is_valid_pdf, read_cached_pdf, save_pdf
from utils.timezone import IST

logger = get_logger(__name__)

router = APIRouter(prefix="/orders", tags=["orders"])

ZERO = Decimal("0.00")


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
    paid = (
        db.query(func.coalesce(func.sum(OrderPayments.amount), 0))
        .filter(OrderPayments.order_id == order.id, OrderPayments.tenant_id == order.tenant_id)
        .scalar()
    )
    order.amount_paid = money(_dec(paid))
    order.payment_status = _payment_status_for(order.total, order.amount_paid)


def _balance(order) -> Decimal:
    if order.order_status == OrderStatus.CANCELLED:
        return ZERO
    return max(ZERO, money(_dec(order.total) - _dec(order.amount_paid)))


def _get_order_or_404(db: Session, order_id, tenant_id=None) -> Orders:
    q = db.query(Orders).filter(Orders.id == order_id)
    if tenant_id is not None:
        q = q.filter(Orders.tenant_id == tenant_id)
    order = q.first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    return order


def _validate_customer_for_tenant(db: Session, tenant_id, customer_id) -> Customers:
    customer = (
        db.query(Customers)
        .filter(Customers.id == customer_id, Customers.tenant_id == tenant_id)
        .first()
    )
    if not customer:
        raise HTTPException(status_code=404, detail="Customer not found in this workspace")
    if not customer.is_active:
        raise HTTPException(status_code=400, detail="Customer is inactive")
    return customer


def _load_products_for_items(db: Session, tenant_id, items: list) -> dict[str, Products]:
    product_ids = list({i.product_id for i in items})
    if not product_ids:
        return {}
    products = (
        db.query(Products)
        .filter(Products.tenant_id == tenant_id, Products.id.in_(product_ids))
        .all()
    )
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


def _rates(db: Session, tenant_id) -> tuple[Decimal, Decimal]:
    business = db.query(BusinessSettings).filter(BusinessSettings.tenant_id == tenant_id).first()
    tax_rate = (_dec(business.tax_rate) / Decimal("100")) if business else ZERO
    shipping_rate = (_dec(business.shipping_rate) / Decimal("100")) if business else ZERO
    return tax_rate, shipping_rate


def _build_items(db: Session, tenant_id, items: list) -> tuple[list[dict], Decimal]:
    products_by_id = _load_products_for_items(db, tenant_id, items)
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
            "tenant_id": tenant_id,
            "product_id": item.product_id,
            "quantity_kg": item.quantity_kg,
            "price_per_kg": item.price_per_kg,
            "cost_price_per_kg": cost_price,
            "line_total": line_total,
            "profit": profit,
            "unit": product.unit or "kg",
        })
    return rows, subtotal


def _payments_payload(db: Session, tenant_id, order_id) -> list[dict]:
    rows = (
        db.query(OrderPayments)
        .filter(OrderPayments.tenant_id == tenant_id, OrderPayments.order_id == order_id)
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


def _whatsapp_payload(db: Session, tenant_id, order_id) -> list[dict]:
    try:
        with db.begin_nested():
            rows = (
                db.query(WhatsAppMessages)
                .filter(WhatsAppMessages.tenant_id == tenant_id, WhatsAppMessages.order_id == order_id)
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


def _deliveries_payload(db: Session, tenant_id, order_id) -> list[dict]:
    try:
        with db.begin_nested():
            deliveries = (
                db.query(OrderDeliveries, Users.name.label("user_name"))
                .outerjoin(Users, Users.id == OrderDeliveries.delivered_by)
                .filter(OrderDeliveries.tenant_id == tenant_id, OrderDeliveries.order_id == order_id)
                .order_by(OrderDeliveries.created_at.asc())
                .all()
            )
            if not deliveries:
                return []
            delivery_ids = [d.OrderDeliveries.id for d in deliveries]
            item_rows = (
                db.query(OrderDeliveryItems, Products.product_name, OrderItems.unit)
                .join(Products, Products.id == OrderDeliveryItems.product_id)
                .join(OrderItems, OrderItems.id == OrderDeliveryItems.order_item_id)
                .filter(
                    OrderDeliveryItems.tenant_id == tenant_id,
                    OrderDeliveryItems.delivery_id.in_(delivery_ids),
                )
                .all()
            )
    except ProgrammingError:
        logger.warning("order_deliveries table missing: run `alembic upgrade head`")
        return []

    by_delivery: dict[str, list[dict]] = {}
    for row in item_rows:
        di = row.OrderDeliveryItems
        by_delivery.setdefault(str(di.delivery_id), []).append({
            "order_item_id": str(di.order_item_id),
            "product_id": str(di.product_id),
            "product_name": row.product_name,
            "quantity_kg": float(di.quantity_kg),
            "unit": row.unit,
        })

    return [
        {
            "id": str(d.OrderDeliveries.id),
            "note": d.OrderDeliveries.note,
            "delivered_by_name": d.user_name,
            "created_at": d.OrderDeliveries.created_at.isoformat(),
            "items": by_delivery.get(str(d.OrderDeliveries.id), []),
        }
        for d in deliveries
    ]


def _sync_delivery_state(db: Session, order: Orders) -> None:
    items = (
        db.query(OrderItems)
        .filter(OrderItems.tenant_id == order.tenant_id, OrderItems.order_id == order.id)
        .all()
    )
    if not items:
        return

    delivered_by_item = dict(
        db.query(
            OrderDeliveryItems.order_item_id,
            func.coalesce(func.sum(OrderDeliveryItems.quantity_kg), 0),
        )
        .join(OrderDeliveries, OrderDeliveries.id == OrderDeliveryItems.delivery_id)
        .filter(OrderDeliveries.tenant_id == order.tenant_id, OrderDeliveries.order_id == order.id)
        .group_by(OrderDeliveryItems.order_item_id)
        .all()
    )

    any_delivered = False
    all_delivered = True
    for item in items:
        delivered = _dec(delivered_by_item.get(item.id, 0))
        item.delivered_kg = delivered
        if delivered > 0:
            any_delivered = True
        if delivered < _dec(item.quantity_kg):
            all_delivered = False

    if order.order_status == OrderStatus.CANCELLED:
        return

    if all_delivered:
        order.order_status = OrderStatus.FULFILLED
        _issue_invoice(db, order)
    elif any_delivered:
        order.order_status = OrderStatus.PARTIAL
    else:
        order.order_status = OrderStatus.PENDING


def _record_delivery_rows(
    db: Session,
    order: Orders,
    item_quantities: list[tuple[OrderItems, Decimal]],
    note: str | None,
    delivered_by: uuid.UUID | None,
    is_partial: bool,
) -> None:
    tenant_id = order.tenant_id
    delivery = OrderDeliveries(tenant_id=tenant_id, order_id=order.id, note=note, delivered_by=delivered_by)
    db.add(delivery)
    db.flush()

    suffix = " (part delivery)" if is_partial else ""
    for order_item, qty in item_quantities:
        if qty <= 0:
            continue
        db.add(OrderDeliveryItems(
            tenant_id=tenant_id,
            delivery_id=delivery.id,
            order_item_id=order_item.id,
            product_id=order_item.product_id,
            quantity_kg=qty,
        ))
        db.add(InventoryTransactions(
            tenant_id=tenant_id,
            product_id=order_item.product_id,
            action=InventoryActions.DEDUCT,
            quantity_kg=qty,
            notes=f"Deducted for Order {order.order_number}{suffix}",
        ))

    db.flush()
    _sync_delivery_state(db, order)


@router.get("/", response_model=OrdersListResponse)
def get_orders(
    search: str = Query(None),
    status: str = Query(None),
    payment_status: str = Query(None),
    customer_id: uuid.UUID = Query(None),
    due: bool = Query(False, description="Only orders with money still to collect"),
    limit: int = Query(200, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: TenantContext = Depends(get_tenant_context),
):
    tenant_id = current_user.tenant_id
    items_count = (
        db.query(
            OrderItems.order_id,
            func.count(OrderItems.id).label("n"),
            func.coalesce(func.sum(OrderItems.quantity_kg), 0).label("total_kg"),
            func.coalesce(func.sum(OrderItems.delivered_kg), 0).label("delivered_kg"),
        )
        .filter(OrderItems.tenant_id == tenant_id)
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
            func.coalesce(items_count.c.total_kg, 0).label("total_kg"),
            func.coalesce(items_count.c.delivered_kg, 0).label("delivered_kg"),
        )
        .outerjoin(items_count, items_count.c.order_id == Orders.id)
        .filter(Orders.tenant_id == tenant_id)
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
            "total_kg": round(float(r.total_kg or 0), 2),
            "delivered_kg": round(float(r.delivered_kg or 0), 2),
            "order_status": r.order_status.name,
            "payment_status": r.payment_status.name,
            "created_at": r.created_at.isoformat(),
        })

    return {"message": "Orders fetched successfully", "count": len(data), "data": data}


def _bill_static(db: Session, order: Orders) -> dict:
    business = db.query(BusinessSettings).filter(BusinessSettings.tenant_id == order.tenant_id).first()
    if not business:
        raise HTTPException(status_code=404, detail="Business settings not found")

    items = (
        db.query(OrderItems, Products.product_name)
        .join(Products, Products.id == OrderItems.product_id)
        .filter(OrderItems.tenant_id == order.tenant_id, OrderItems.order_id == order.id)
        .all()
    )
    customer = (
        db.query(Customers)
        .filter(Customers.tenant_id == order.tenant_id, Customers.id == order.customer_id)
        .first()
    )

    subtotal = _dec(order.subtotal)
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
            "logo_url": business.logo_url,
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
    if not order.invoice_number:
        order.invoice_number = generate_invoice_number(db, order.tenant_id)
    if not order.invoiced_at:
        order.invoiced_at = datetime.now(timezone.utc)
    if not order.invoice_snapshot:
        order.invoice_snapshot = _bill_static(db, order)


def _invoice_data(db: Session, order: Orders) -> dict:
    issued = order.order_status == OrderStatus.FULFILLED
    if issued and not (order.invoice_snapshot and order.invoice_number and order.invoiced_at):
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


@router.get("/{order_id}/invoice", response_model=InvoiceResponse)
def get_invoice(
    order_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: TenantContext = Depends(get_tenant_context),
):
    order = _get_order_or_404(db, order_id, tenant_id=current_user.tenant_id)
    return _invoice_data(db, order)


@router.get("/{order_id}")
def get_order(
    order_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: TenantContext = Depends(get_tenant_context),
):
    tenant_id = current_user.tenant_id
    order = _get_order_or_404(db, order_id, tenant_id=tenant_id)

    items = (
        db.query(OrderItems, Products.product_name, Products.product_image)
        .join(Products, Products.id == OrderItems.product_id)
        .filter(OrderItems.tenant_id == tenant_id, OrderItems.order_id == order_id)
        .all()
    )

    is_admin = current_user.role == "admin"
    customer = (
        db.query(Customers)
        .filter(Customers.tenant_id == tenant_id, Customers.id == order.customer_id)
        .first()
    )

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
        "payments": _payments_payload(db, tenant_id, order.id),
        "deliveries": _deliveries_payload(db, tenant_id, order.id),
        "whatsapp": _whatsapp_payload(db, tenant_id, order.id),
        "items": [
            {
                "id": str(item.OrderItems.id),
                "product_id": str(item.OrderItems.product_id),
                "product_name": item.product_name,
                "image": item.product_image,
                "quantity_kg": float(item.OrderItems.quantity_kg),
                "delivered_kg": float(item.OrderItems.delivered_kg or 0),
                "remaining_kg": float(max(ZERO, _dec(item.OrderItems.quantity_kg) - _dec(item.OrderItems.delivered_kg))),
                "price_per_kg": float(item.OrderItems.price_per_kg),
                "cost_price_per_kg": float(item.OrderItems.cost_price_per_kg)
                if (is_admin and item.OrderItems.cost_price_per_kg is not None)
                else None,
                "line_total": float(item.OrderItems.line_total),
                "profit": float(item.OrderItems.profit)
                if (is_admin and item.OrderItems.profit is not None)
                else None,
                "unit": item.OrderItems.unit,
            }
            for item in items
        ],
    }


@router.post("/", status_code=status.HTTP_201_CREATED)
def create_order(
    payload: CreateOrderRequest,
    db: Session = Depends(get_db),
    current_user: TenantContext = Depends(get_tenant_context),
):
    tenant_id = current_user.tenant_id
    if not payload.items:
        raise HTTPException(status_code=400, detail="Add at least one product")

    try:
        _validate_customer_for_tenant(db, tenant_id, payload.customer_id)
        order_num = generate_order_number(db, tenant_id)
        order_items_data, subtotal = _build_items(db, tenant_id, payload.items)

        tax_rate, shipping_rate = _rates(db, tenant_id)
        tax = money(subtotal * tax_rate)
        shipping = money(subtotal * shipping_rate)
        total = money(subtotal + tax + shipping)

        new_order = Orders(
            tenant_id=tenant_id,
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

        return {"message": "Order created successfully", "order_id": str(new_order.id), "order_number": order_num}

    except Exception:
        db.rollback()
        logger.error("Error creating order", exc_info=True)
        raise


@router.patch("/{order_id}", response_model=dict)
def update_order(
    order_id: uuid.UUID,
    payload: CreateOrderRequest,
    db: Session = Depends(get_db),
    current_user: TenantContext = Depends(get_tenant_context),
):
    tenant_id = current_user.tenant_id
    order = _get_order_or_404(db, order_id, tenant_id=tenant_id)

    try:
        def _items_match(existing_items: list[OrderItems], incoming_items: list) -> bool:
            def norm(rows):
                return sorted(
                    [(str(i.product_id), _dec(i.quantity_kg), _dec(i.price_per_kg)) for i in rows],
                    key=lambda x: x[0],
                )
            return norm(existing_items) == norm(incoming_items)

        has_payments = _dec(order.amount_paid) > 0
        edit_mode = "full"
        if order.order_status == OrderStatus.CANCELLED:
            edit_mode = "none"
        elif order.order_status == OrderStatus.FULFILLED:
            edit_mode = "notes_only"
        elif has_payments or order.order_status == OrderStatus.PARTIAL:
            edit_mode = "limited"

        if edit_mode == "none":
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Cancelled orders cannot be edited")

        existing_items = (
            db.query(OrderItems)
            .filter(OrderItems.tenant_id == tenant_id, OrderItems.order_id == order.id)
            .all()
        )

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
            return {"message": "Order updated successfully"}

        if not payload.items:
            raise HTTPException(status_code=400, detail="Add at least one product")

        _validate_customer_for_tenant(db, tenant_id, payload.customer_id)
        order.customer_id = payload.customer_id
        order.customer_name = payload.customer_name
        order.customer_phone_number = payload.customer_phone_number
        order.notes = payload.notes

        order_items_data, subtotal = _build_items(db, tenant_id, payload.items)
        db.query(OrderItems).filter(OrderItems.tenant_id == tenant_id, OrderItems.order_id == order.id).delete()
        for item_data in order_items_data:
            db.add(OrderItems(order_id=order.id, **item_data))

        tax_rate, shipping_rate = _rates(db, tenant_id)
        tax = money(subtotal * tax_rate)
        shipping = money(subtotal * shipping_rate)
        order.subtotal = subtotal
        order.total = money(subtotal + tax + shipping)
        order.payment_status = _payment_status_for(order.total, order.amount_paid)

        db.commit()
        return {"message": "Order updated successfully"}

    except Exception:
        db.rollback()
        logger.error("Error updating order", exc_info=True)
        raise


@router.delete("/{order_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_order(
    order_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: TenantContext = Depends(admin_required),
):
    tenant_id = current_user.tenant_id
    order = _get_order_or_404(db, order_id, tenant_id=tenant_id)

    try:
        db.query(OrderDeliveries).filter(OrderDeliveries.tenant_id == tenant_id, OrderDeliveries.order_id == order.id).delete()
        db.query(OrderPayments).filter(OrderPayments.tenant_id == tenant_id, OrderPayments.order_id == order.id).delete()
        db.query(OrderItems).filter(OrderItems.tenant_id == tenant_id, OrderItems.order_id == order.id).delete()
        db.delete(order)
        db.commit()
        return None
    except Exception:
        db.rollback()
        logger.error("Error deleting order", exc_info=True)
        raise


@router.patch("/{order_id}/status/", response_model=dict)
def update_order_status(
    order_id: uuid.UUID,
    payload: dict,
    db: Session = Depends(get_db),
    current_user: TenantContext = Depends(get_tenant_context),
):
    tenant_id = current_user.get("tenant_id")
    order = _get_order_or_404(db, order_id, tenant_id=tenant_id)
    effective_tid = getattr(order, "tenant_id", None) or tenant_id

    new_status_str = payload.get("status")
    try:
        new_status = OrderStatus[new_status_str.upper()]
    except (KeyError, AttributeError):
        raise HTTPException(status_code=400, detail=f"Invalid status: {new_status_str}")

    if order.order_status == new_status:
        return {"message": "Status is already set to this value", "status": order.order_status.name}

    if order.order_status in (OrderStatus.CANCELLED, OrderStatus.FULFILLED):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Order status is locked ({order.order_status.value})",
        )

    if new_status == OrderStatus.CANCELLED:
        if order.order_status == OrderStatus.PARTIAL:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Some items are already delivered for this order. Remove the delivery first, then cancel.",
            )
        if _dec(order.amount_paid) > 0:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Money was received for this order. Remove the payment first, then cancel.",
            )

    if new_status == OrderStatus.FULFILLED:
        delivered_by = None
        try:
            delivered_by = uuid.UUID(str(current_user.get("sub")))
        except (TypeError, ValueError):
            pass

        order_items = (
            db.query(OrderItems)
            .filter(OrderItems.tenant_id == effective_tid, OrderItems.order_id == order.id)
            .all()
        )
        remaining_rows = [
            (item, max(ZERO, _dec(item.quantity_kg) - _dec(item.delivered_kg)))
            for item in order_items
        ]
        remaining_rows = [(item, rem) for item, rem in remaining_rows if rem > 0]
        if remaining_rows:
            _record_delivery_rows(db, order, remaining_rows, note=None, delivered_by=delivered_by, is_partial=False)
        else:
            _issue_invoice(db, order)
            order.order_status = OrderStatus.FULFILLED
    else:
        order.order_status = new_status

    db.commit()
    return {"message": "Status updated successfully", "status": order.order_status.name}


@router.post("/{order_id}/deliveries", status_code=status.HTTP_201_CREATED)
def record_delivery(
    order_id: uuid.UUID,
    payload: RecordDeliveryRequest,
    db: Session = Depends(get_db),
    current_user: TenantContext = Depends(get_tenant_context),
):
    tenant_id = current_user.get("tenant_id")
    order = _get_order_or_404(db, order_id, tenant_id=tenant_id)
    effective_tid = getattr(order, "tenant_id", None) or tenant_id

    if order.order_status == OrderStatus.CANCELLED:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This order is cancelled")
    if order.order_status == OrderStatus.FULFILLED:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This order is already fully delivered")
    if not payload.items:
        raise HTTPException(status_code=400, detail="Select at least one item to deliver")

    order_items = (
        db.query(OrderItems)
        .filter(OrderItems.tenant_id == effective_tid, OrderItems.order_id == order.id)
        .all()
    )
    by_item_id = {str(i.id): i for i in order_items}
    by_product_id: dict[str, list[OrderItems]] = {}
    for i in order_items:
        by_product_id.setdefault(str(i.product_id), []).append(i)

    seen_items: set[uuid.UUID] = set()
    to_deliver: list[tuple[OrderItems, Decimal]] = []

    for entry in payload.items:
        target = None
        if entry.order_item_id:
            target = by_item_id.get(str(entry.order_item_id))
        elif entry.product_id:
            matches = by_product_id.get(str(entry.product_id), [])
            if len(matches) == 1:
                target = matches[0]
            elif len(matches) > 1:
                raise HTTPException(status_code=400, detail="Multiple lines share this product; specify order_item_id")

        if not target:
            raise HTTPException(status_code=404, detail="Order item not found")
        if target.id in seen_items:
            raise HTTPException(status_code=400, detail="Duplicate item in delivery request")
        seen_items.add(target.id)

        qty = _dec(entry.quantity_kg)
        remaining = max(ZERO, _dec(target.quantity_kg) - _dec(target.delivered_kg))
        if qty <= 0:
            raise HTTPException(status_code=400, detail="Delivery quantity must be greater than 0")
        if qty > remaining:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"Only {remaining} remaining for this item")
        to_deliver.append((target, qty))

    delivered_by = None
    try:
        delivered_by = uuid.UUID(str(current_user.get("sub")))
    except (TypeError, ValueError):
        pass

    deliver_map = {item.id: qty for item, qty in to_deliver}
    is_partial = any(
        (_dec(item.delivered_kg) + deliver_map.get(item.id, ZERO)) < _dec(item.quantity_kg)
        for item in order_items
    )

    try:
        _record_delivery_rows(db, order, to_deliver, note=payload.note, delivered_by=delivered_by, is_partial=is_partial)
        db.commit()
        db.refresh(order)
        return {
            "message": "Delivery recorded",
            "order_status": order.order_status.name,
            "deliveries": _deliveries_payload(db, effective_tid, order.id),
        }
    except Exception:
        db.rollback()
        logger.error("Error recording delivery", exc_info=True)
        raise


@router.delete("/{order_id}/deliveries/{delivery_id}", response_model=dict)
def delete_delivery(
    order_id: uuid.UUID,
    delivery_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: TenantContext = Depends(admin_required),
):
    tenant_id = current_user.get("tenant_id")
    order = _get_order_or_404(db, order_id, tenant_id=tenant_id)
    effective_tid = getattr(order, "tenant_id", None) or tenant_id

    if order.order_status == OrderStatus.FULFILLED:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Order is already fully delivered and invoiced",
        )

    delivery = (
        db.query(OrderDeliveries)
        .filter(
            OrderDeliveries.tenant_id == effective_tid,
            OrderDeliveries.id == delivery_id,
            OrderDeliveries.order_id == order.id,
        )
        .first()
    )
    if not delivery:
        raise HTTPException(status_code=404, detail="Delivery not found")

    try:
        delivery_items = (
            db.query(OrderDeliveryItems)
            .filter(OrderDeliveryItems.tenant_id == effective_tid, OrderDeliveryItems.delivery_id == delivery.id)
            .all()
        )
        for di in delivery_items:
            if _dec(di.quantity_kg) > 0:
                db.add(InventoryTransactions(
                    tenant_id=effective_tid,
                    product_id=di.product_id,
                    action=InventoryActions.ADD,
                    quantity_kg=di.quantity_kg,
                    notes=f"Restored from undone delivery for Order {order.order_number}",
                ))

        db.delete(delivery)
        db.flush()
        _sync_delivery_state(db, order)
        db.commit()
        db.refresh(order)
        return {
            "message": "Delivery removed",
            "order_status": order.order_status.name,
            "deliveries": _deliveries_payload(db, effective_tid, order.id),
        }
    except Exception:
        db.rollback()
        logger.error("Error deleting delivery", exc_info=True)
        raise


@router.post("/{order_id}/payments", status_code=status.HTTP_201_CREATED)
def record_payment(
    order_id: uuid.UUID,
    payload: RecordPaymentRequest,
    db: Session = Depends(get_db),
    current_user: TenantContext = Depends(get_tenant_context),
):
    tenant_id = current_user.get("tenant_id")
    order = _get_order_or_404(db, order_id, tenant_id=tenant_id)
    effective_tid = getattr(order, "tenant_id", None) or tenant_id

    if order.order_status == OrderStatus.CANCELLED:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This order is cancelled")

    amount = money(_dec(payload.amount))
    balance = _balance(order)
    if balance <= 0:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This order is already fully paid")
    if amount > balance:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"Only ₹{balance} is due on this order")

    try:
        received_by = None
        try:
            received_by = uuid.UUID(str(current_user.get("sub")))
        except (TypeError, ValueError):
            pass

        db.add(OrderPayments(
            tenant_id=effective_tid,
            order_id=order.id,
            amount=amount,
            note=payload.note,
            received_by=received_by,
        ))
        db.flush()
        _sync_payment_totals(db, order)
        db.commit()
        db.refresh(order)
        return {
            "message": "Payment recorded",
            **_money_summary(order),
            "payments": _payments_payload(db, effective_tid, order.id),
        }
    except Exception:
        db.rollback()
        logger.error("Error recording payment", exc_info=True)
        raise


@router.delete("/{order_id}/payments/{payment_id}", response_model=dict)
def delete_payment(
    order_id: uuid.UUID,
    payment_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: TenantContext = Depends(admin_required),
):
    tenant_id = current_user.get("tenant_id")
    order = _get_order_or_404(db, order_id, tenant_id=tenant_id)
    effective_tid = getattr(order, "tenant_id", None) or tenant_id
    payment = (
        db.query(OrderPayments)
        .filter(
            OrderPayments.tenant_id == effective_tid,
            OrderPayments.id == payment_id,
            OrderPayments.order_id == order.id,
        )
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
        return {
            "message": "Payment removed",
            **_money_summary(order),
            "payments": _payments_payload(db, effective_tid, order.id),
        }
    except Exception:
        db.rollback()
        logger.error("Error deleting payment", exc_info=True)
        raise


@router.patch("/{order_id}/payment-status/", response_model=dict)
def update_payment_status(
    order_id: uuid.UUID,
    payload: dict,
    db: Session = Depends(get_db),
    current_user: TenantContext = Depends(get_tenant_context),
):
    order = _get_order_or_404(db, order_id, tenant_id=current_user.get("tenant_id"))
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
    """The bill PDF for an order (cached in tenant-scoped storage) + its file name."""
    invoice_data = _invoice_data(db, order)
    doc_name = invoice_data["invoice_number"] or order.order_number
    tenant_id = getattr(order, "tenant_id", None)

    fingerprint = hashlib.sha256(
        json.dumps(invoice_data, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()[:10]
    download_filename = f"{doc_name}.pdf"
    storage_filename = f"{doc_name}-{fingerprint}.pdf"

    cached = read_cached_pdf(storage_filename, folder="invoices", tenant_id=tenant_id)
    if cached:
        return cached, download_filename

    pdf_bytes = generate_invoice_pdf_content(invoice_data)
    if not is_valid_pdf(pdf_bytes):
        raise HTTPException(status_code=500, detail="Failed to generate PDF")

    try:
        save_pdf(pdf_bytes, storage_filename, folder="invoices", tenant_id=tenant_id)
    except Exception as e:
        logger.error("Failed to upload PDF: %s", e)

    return pdf_bytes, download_filename


@router.get("/{order_id}/invoice.pdf")
def download_invoice(
    order_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: TenantContext = Depends(get_tenant_context),
):
    order = _get_order_or_404(db, order_id, tenant_id=current_user.tenant_id)
    pdf_bytes, download_filename = invoice_pdf_bytes(db, order)
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename={download_filename}"},
    )
