from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, Query
from sqlalchemy import and_, case, func
from sqlalchemy.orm import Session

from core.logger import get_logger
from database.database import get_db
from database.database_models import OrderItems, Orders, OrderStatus, PaymentStatus, Products
from dependencies.auth import TenantContext
from dependencies.roles import admin_required
from schemas.pydantic_models import (
    ProfitOrdersResponse,
    ProfitProductsResponse,
    ProfitSummaryResponse,
)
from utils.timezone import IST, ist_date_range_bounds, ist_day_bounds, ist_month_to_date_bounds, now_ist
from utils.ttl_cache import TTLCache

logger = get_logger(__name__)

router = APIRouter(prefix="/profit", tags=["profit"])

_summary_cache: TTLCache[dict] = TTLCache(ttl_seconds=10, maxsize=256)


@router.get("/summary", response_model=ProfitSummaryResponse)
def get_profit_summary(
    from_date: date | None = Query(None),
    to_date: date | None = Query(None),
    db: Session = Depends(get_db),
    current_user: TenantContext = Depends(admin_required),
):
    tenant_id = current_user.tenant_id
    has_range = from_date is not None or to_date is not None
    cache_key = ("profit_summary_v3", str(tenant_id), str(from_date), str(to_date))

    def _compute() -> dict:
        as_of_ist = now_ist()
        today_utc_start, today_utc_end = ist_day_bounds(as_of_ist.date())
        month_utc_start, month_utc_end = ist_month_to_date_bounds(as_of_ist)
        range_utc_start, range_utc_end = ist_date_range_bounds(from_date, to_date) if has_range else (None, None)

        order_profit_subq = (
            db.query(
                OrderItems.order_id.label("order_id"),
                func.sum(OrderItems.profit).label("profit"),
            )
            .filter(OrderItems.tenant_id == tenant_id)
            .group_by(OrderItems.order_id)
            .subquery()
        )

        profit_col = order_profit_subq.c.profit
        created_at = Orders.created_at

        def _profit_case(extra_filter):
            cond = and_(profit_col.isnot(None), extra_filter)
            return case((cond, profit_col), else_=0)

        def _count_case(extra_filter):
            return case((extra_filter, 1), else_=0)

        range_conds = []
        if range_utc_start is not None:
            range_conds.append(created_at >= range_utc_start)
        if range_utc_end is not None:
            range_conds.append(created_at < range_utc_end)
        range_cond = and_(*range_conds) if range_conds else True

        cols = [
            func.coalesce(func.sum(case((profit_col.isnot(None), profit_col), else_=0)), 0).label("accrued_total"),
            func.coalesce(
                func.sum(_profit_case(and_(created_at >= today_utc_start, created_at < today_utc_end))), 0
            ).label("accrued_today"),
            func.coalesce(
                func.sum(_profit_case(and_(created_at >= month_utc_start, created_at < month_utc_end))), 0
            ).label("accrued_month"),
            func.coalesce(
                func.sum(
                    case(
                        (and_(profit_col.isnot(None), Orders.payment_status == PaymentStatus.PAID), profit_col),
                        else_=0,
                    )
                ),
                0,
            ).label("realized_total"),
            func.coalesce(
                func.sum(
                    case(
                        (
                            and_(
                                profit_col.isnot(None),
                                Orders.payment_status == PaymentStatus.PAID,
                                created_at >= today_utc_start,
                                created_at < today_utc_end,
                            ),
                            profit_col,
                        ),
                        else_=0,
                    )
                ),
                0,
            ).label("realized_today"),
            func.coalesce(
                func.sum(
                    case(
                        (
                            and_(
                                profit_col.isnot(None),
                                Orders.payment_status == PaymentStatus.PAID,
                                created_at >= month_utc_start,
                                created_at < month_utc_end,
                            ),
                            profit_col,
                        ),
                        else_=0,
                    )
                ),
                0,
            ).label("realized_month"),
            func.coalesce(func.sum(_count_case(True)), 0).label("fulfilled_orders_total"),
            func.coalesce(func.sum(_count_case(and_(created_at >= today_utc_start, created_at < today_utc_end))), 0).label(
                "fulfilled_orders_today"
            ),
            func.coalesce(func.sum(_count_case(and_(created_at >= month_utc_start, created_at < month_utc_end))), 0).label(
                "fulfilled_orders_month"
            ),
            func.coalesce(func.sum(_count_case(Orders.payment_status == PaymentStatus.PAID)), 0).label(
                "realized_orders_total"
            ),
            func.coalesce(
                func.sum(
                    _count_case(
                        and_(
                            Orders.payment_status == PaymentStatus.PAID,
                            created_at >= today_utc_start,
                            created_at < today_utc_end,
                        )
                    )
                ),
                0,
            ).label("realized_orders_today"),
            func.coalesce(
                func.sum(
                    _count_case(
                        and_(
                            Orders.payment_status == PaymentStatus.PAID,
                            created_at >= month_utc_start,
                            created_at < month_utc_end,
                        )
                    )
                ),
                0,
            ).label("realized_orders_month"),
            func.coalesce(func.sum(case((profit_col.is_(None), 1), else_=0)), 0).label("missing_profit_orders_total"),
        ]
        if has_range:
            cols.extend([
                func.coalesce(func.sum(_profit_case(range_cond)), 0).label("accrued_range"),
                func.coalesce(
                    func.sum(_profit_case(and_(Orders.payment_status == PaymentStatus.PAID, range_cond))), 0
                ).label("realized_range"),
                func.coalesce(func.sum(_count_case(range_cond)), 0).label("fulfilled_orders_range"),
                func.coalesce(
                    func.sum(_count_case(and_(Orders.payment_status == PaymentStatus.PAID, range_cond))), 0
                ).label("realized_orders_range"),
            ])

        row = (
            db.query(*cols)
            .outerjoin(order_profit_subq, order_profit_subq.c.order_id == Orders.id)
            .filter(Orders.tenant_id == tenant_id, Orders.order_status == OrderStatus.FULFILLED)
            .one()
        )

        return {
            "currency": "INR",
            "as_of": as_of_ist.isoformat(),
            "accrued": {
                "total_profit": round(float(row.accrued_total or 0), 2),
                "today_profit": round(float(row.accrued_today or 0), 2),
                "month_profit": round(float(row.accrued_month or 0), 2),
                "range_profit": round(float(row.accrued_range or 0), 2) if has_range else None,
            },
            "realized": {
                "total_profit": round(float(row.realized_total or 0), 2),
                "today_profit": round(float(row.realized_today or 0), 2),
                "month_profit": round(float(row.realized_month or 0), 2),
                "range_profit": round(float(row.realized_range or 0), 2) if has_range else None,
            },
            "fulfilled_orders_total": int(row.fulfilled_orders_total or 0),
            "fulfilled_orders_today": int(row.fulfilled_orders_today or 0),
            "fulfilled_orders_month": int(row.fulfilled_orders_month or 0),
            "fulfilled_orders_range": int(row.fulfilled_orders_range or 0) if has_range else None,
            "realized_orders_total": int(row.realized_orders_total or 0),
            "realized_orders_today": int(row.realized_orders_today or 0),
            "realized_orders_month": int(row.realized_orders_month or 0),
            "realized_orders_range": int(row.realized_orders_range or 0) if has_range else None,
            "missing_profit_orders_total": int(row.missing_profit_orders_total or 0),
        }

    return _summary_cache.get_or_set(cache_key, _compute)


@router.get("/products", response_model=ProfitProductsResponse)
def get_profit_by_product(
    from_date: date | None = Query(None),
    to_date: date | None = Query(None),
    db: Session = Depends(get_db),
    current_user: TenantContext = Depends(admin_required),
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
            func.coalesce(func.sum(OrderItems.profit), 0).label("profit"),
        )
        .join(OrderItems, OrderItems.product_id == Products.id)
        .join(Orders, Orders.id == OrderItems.order_id)
        .filter(
            Products.tenant_id == tenant_id,
            OrderItems.tenant_id == tenant_id,
            Orders.tenant_id == tenant_id,
            Orders.order_status == OrderStatus.FULFILLED,
            OrderItems.profit.isnot(None),
        )
        .group_by(Products.id, Products.product_name, Products.unit)
    )

    if start_utc is not None:
        q = q.filter(Orders.created_at >= start_utc)
    if end_utc is not None:
        q = q.filter(Orders.created_at < end_utc)

    rows = q.order_by(func.sum(OrderItems.profit).desc()).all()

    items = []
    for r in rows:
        revenue = float(r.revenue or 0)
        profit = float(r.profit or 0)
        margin = (profit / revenue * 100) if revenue > 0 else None
        items.append(
            {
                "product_id": r.product_id,
                "product_name": r.product_name,
                "quantity_sold_kg": float(r.quantity_sold_kg or 0),
                "unit": r.unit,
                "revenue": round(revenue, 2),
                "profit": round(profit, 2),
                "margin_percent": round(margin, 2) if margin is not None else None,
            }
        )

    return {
        "currency": "INR",
        "period": {
            "from": from_date.isoformat() if from_date else None,
            "to": to_date.isoformat() if to_date else None,
            "timezone": "Asia/Kolkata",
        },
        "items": items,
    }


@router.get("/orders", response_model=ProfitOrdersResponse)
def get_profit_by_order(
    from_date: date | None = Query(None),
    to_date: date | None = Query(None),
    db: Session = Depends(get_db),
    current_user: TenantContext = Depends(admin_required),
):
    tenant_id = current_user.tenant_id
    start_utc, end_utc = ist_date_range_bounds(from_date, to_date)

    order_profit_subq = (
        db.query(
            OrderItems.order_id.label("order_id"),
            func.sum(OrderItems.line_total).label("revenue"),
            func.sum(OrderItems.profit).label("profit"),
        )
        .filter(OrderItems.tenant_id == tenant_id, OrderItems.profit.isnot(None))
        .group_by(OrderItems.order_id)
        .subquery()
    )

    q = (
        db.query(
            Orders.id.label("order_id"),
            Orders.order_number.label("order_number"),
            Orders.created_at.label("created_at"),
            Orders.payment_status.label("payment_status"),
            order_profit_subq.c.revenue.label("revenue"),
            order_profit_subq.c.profit.label("profit"),
        )
        .join(order_profit_subq, order_profit_subq.c.order_id == Orders.id)
        .filter(Orders.tenant_id == tenant_id, Orders.order_status == OrderStatus.FULFILLED)
    )

    if start_utc is not None:
        q = q.filter(Orders.created_at >= start_utc)
    if end_utc is not None:
        q = q.filter(Orders.created_at < end_utc)

    rows = q.order_by(Orders.created_at.desc()).all()

    orders = [
        {
            "order_id": r.order_id,
            "order_number": r.order_number,
            "order_date": r.created_at.astimezone(IST).strftime("%Y-%m-%d"),
            "payment_status": r.payment_status.name,
            "revenue": round(float(r.revenue or 0), 2),
            "profit": round(float(r.profit or 0), 2),
        }
        for r in rows
    ]

    return {
        "currency": "INR",
        "period": {
            "from": from_date.isoformat() if from_date else None,
            "to": to_date.isoformat() if to_date else None,
            "timezone": "Asia/Kolkata",
        },
        "orders": orders,
    }
