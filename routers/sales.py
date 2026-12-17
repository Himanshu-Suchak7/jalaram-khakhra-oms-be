from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, Query
from sqlalchemy import and_, case, func
from sqlalchemy.orm import Session

from core.logger import get_logger
from database.database import get_db
from database.database_models import OrderItems, Orders, OrderStatus, PaymentStatus, Products
from dependencies.auth import TenantContext, get_tenant_context
from schemas.pydantic_models import (
    SalesOrdersResponse,
    SalesProductsResponse,
    SalesSummaryResponse,
)
from utils.timezone import IST, ist_date_range_bounds, ist_day_bounds, ist_month_to_date_bounds, now_ist
from utils.ttl_cache import TTLCache

logger = get_logger(__name__)

router = APIRouter(prefix="/sales", tags=["sales"])

_summary_cache: TTLCache[dict] = TTLCache(ttl_seconds=10, maxsize=256)


def _period_block(total_sales, received, orders_count, paid_orders_count) -> dict:
    total = round(float(total_sales or 0), 2)
    rec = round(float(received or 0), 2)
    return {
        "total_sales": total,
        "received": rec,
        "pending": round(max(0.0, total - rec), 2),
        "orders_count": int(orders_count or 0),
        "paid_orders_count": int(paid_orders_count or 0),
    }


@router.get("/summary", response_model=SalesSummaryResponse)
def get_sales_summary(
    from_date: date | None = Query(None),
    to_date: date | None = Query(None),
    db: Session = Depends(get_db),
    current_user: TenantContext = Depends(get_tenant_context),
):
    tenant_id = current_user.tenant_id
    has_range = from_date is not None or to_date is not None
    cache_key = ("sales_summary_v2", str(tenant_id), str(from_date), str(to_date))

    def _compute() -> dict:
        as_of_ist = now_ist()
        today_utc_start, today_utc_end = ist_day_bounds(as_of_ist.date())
        month_utc_start, month_utc_end = ist_month_to_date_bounds(as_of_ist)
        range_utc_start, range_utc_end = ist_date_range_bounds(from_date, to_date) if has_range else (None, None)

        created_at = Orders.created_at
        received_expr = func.least(func.coalesce(Orders.amount_paid, 0), Orders.total)

        def _sum_case(expr, cond=True):
            return func.coalesce(func.sum(case((cond, expr), else_=0)), 0)

        def _count_case(cond=True):
            return func.coalesce(func.sum(case((cond, 1), else_=0)), 0)

        today_cond = and_(created_at >= today_utc_start, created_at < today_utc_end)
        month_cond = and_(created_at >= month_utc_start, created_at < month_utc_end)

        range_conds = []
        if range_utc_start is not None:
            range_conds.append(created_at >= range_utc_start)
        if range_utc_end is not None:
            range_conds.append(created_at < range_utc_end)
        range_cond = and_(*range_conds) if range_conds else True

        cols = [
            _sum_case(Orders.total).label("all_total"),
            _sum_case(received_expr).label("all_received"),
            _count_case().label("all_orders"),
            _count_case(Orders.payment_status == PaymentStatus.PAID).label("all_paid_orders"),
            _sum_case(Orders.total, today_cond).label("today_total"),
            _sum_case(received_expr, today_cond).label("today_received"),
            _count_case(today_cond).label("today_orders"),
            _count_case(and_(today_cond, Orders.payment_status == PaymentStatus.PAID)).label("today_paid_orders"),
            _sum_case(Orders.total, month_cond).label("month_total"),
            _sum_case(received_expr, month_cond).label("month_received"),
            _count_case(month_cond).label("month_orders"),
            _count_case(and_(month_cond, Orders.payment_status == PaymentStatus.PAID)).label("month_paid_orders"),
        ]
        if has_range:
            cols.extend([
                _sum_case(Orders.total, range_cond).label("range_total"),
                _sum_case(received_expr, range_cond).label("range_received"),
                _count_case(range_cond).label("range_orders"),
                _count_case(and_(range_cond, Orders.payment_status == PaymentStatus.PAID)).label("range_paid_orders"),
            ])

        row = (
            db.query(*cols)
            .filter(Orders.tenant_id == tenant_id, Orders.order_status == OrderStatus.FULFILLED)
            .one()
        )

        return {
            "currency": "INR",
            "as_of": as_of_ist.isoformat(),
            "today": _period_block(row.today_total, row.today_received, row.today_orders, row.today_paid_orders),
            "month": _period_block(row.month_total, row.month_received, row.month_orders, row.month_paid_orders),
            "all": _period_block(row.all_total, row.all_received, row.all_orders, row.all_paid_orders),
            "range": (
                _period_block(row.range_total, row.range_received, row.range_orders, row.range_paid_orders)
                if has_range
                else None
            ),
        }

    return _summary_cache.get_or_set(cache_key, _compute)


@router.get("/products", response_model=SalesProductsResponse)
def get_sales_by_product(
    from_date: date | None = Query(None),
    to_date: date | None = Query(None),
    db: Session = Depends(get_db),
    current_user: TenantContext = Depends(get_tenant_context),
):
    tenant_id = current_user.tenant_id
    start_utc, end_utc = ist_date_range_bounds(from_date, to_date)

    q = (
        db.query(
            Products.id.label("product_id"),
            Products.product_name.label("product_name"),
            Products.unit.label("unit"),
            func.coalesce(func.sum(OrderItems.quantity_kg), 0).label("quantity_sold_kg"),
            func.coalesce(func.sum(OrderItems.line_total), 0).label("revenue"),
        )
        .join(OrderItems, OrderItems.product_id == Products.id)
        .join(Orders, Orders.id == OrderItems.order_id)
        .filter(
            Products.tenant_id == tenant_id,
            OrderItems.tenant_id == tenant_id,
            Orders.tenant_id == tenant_id,
            Orders.order_status == OrderStatus.FULFILLED,
        )
        .group_by(Products.id, Products.product_name, Products.unit)
    )

    if start_utc is not None:
        q = q.filter(Orders.created_at >= start_utc)
    if end_utc is not None:
        q = q.filter(Orders.created_at < end_utc)

    rows = q.order_by(func.sum(OrderItems.line_total).desc()).all()

    return {
        "currency": "INR",
        "period": {
            "from": from_date.isoformat() if from_date else None,
            "to": to_date.isoformat() if to_date else None,
            "timezone": "Asia/Kolkata",
        },
        "items": [
            {
                "product_id": r.product_id,
                "product_name": r.product_name,
                "quantity_sold_kg": float(r.quantity_sold_kg or 0),
                "unit": r.unit,
                "revenue": round(float(r.revenue or 0), 2),
            }
            for r in rows
        ],
    }


@router.get("/orders", response_model=SalesOrdersResponse)
def get_sales_by_order(
    from_date: date | None = Query(None),
    to_date: date | None = Query(None),
    db: Session = Depends(get_db),
    current_user: TenantContext = Depends(get_tenant_context),
):
    tenant_id = current_user.tenant_id
    start_utc, end_utc = ist_date_range_bounds(from_date, to_date)

    q = (
        db.query(
            Orders.id.label("order_id"),
            Orders.order_number.label("order_number"),
            Orders.customer_name.label("customer_name"),
            Orders.created_at.label("created_at"),
            Orders.payment_status.label("payment_status"),
            Orders.total.label("total"),
            Orders.amount_paid.label("amount_paid"),
        )
        .filter(Orders.tenant_id == tenant_id, Orders.order_status == OrderStatus.FULFILLED)
    )

    if start_utc is not None:
        q = q.filter(Orders.created_at >= start_utc)
    if end_utc is not None:
        q = q.filter(Orders.created_at < end_utc)

    rows = q.order_by(Orders.created_at.desc()).all()

    orders = []
    for r in rows:
        total = round(float(r.total or 0), 2)
        paid = round(float(r.amount_paid or 0), 2)
        orders.append({
            "order_id": r.order_id,
            "order_number": r.order_number,
            "customer_name": r.customer_name,
            "order_date": r.created_at.astimezone(IST).strftime("%Y-%m-%d"),
            "payment_status": r.payment_status.name,
            "total": total,
            "amount_paid": paid,
            "balance_due": round(max(0.0, total - paid), 2),
        })

    return {
        "currency": "INR",
        "period": {
            "from": from_date.isoformat() if from_date else None,
            "to": to_date.isoformat() if to_date else None,
            "timezone": "Asia/Kolkata",
        },
        "orders": orders,
    }
