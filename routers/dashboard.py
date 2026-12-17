from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends
from sqlalchemy import and_, case, func
from sqlalchemy.orm import Session

from core.logger import get_logger
from database.database import get_db
from database.database_models import Orders, OrderStatus
from dependencies.auth import TenantContext, get_tenant_context
from dependencies.roles import admin_required
from routers import profit as profit_router
from schemas.pydantic_models import DashboardOverviewResponse, ProfitSummaryResponse
from utils.timezone import IST, now_ist
from utils.ttl_cache import TTLCache

logger = get_logger(__name__)

router = APIRouter(prefix="/dashboard", tags=["dashboard"])

_overview_cache: TTLCache[dict] = TTLCache(ttl_seconds=10, maxsize=256)


@router.get("/overview", response_model=DashboardOverviewResponse)
def get_dashboard_overview(
    db: Session = Depends(get_db),
    current_user: TenantContext = Depends(get_tenant_context),
):
    tenant_id = current_user.tenant_id
    cache_key = ("dashboard_overview_v3", str(tenant_id))

    def _compute() -> dict:
        today_ist = now_ist()

        buckets: list[tuple[str, datetime, datetime]] = []
        for i in range(4, 0, -1):
            start_date_ist = today_ist - timedelta(days=i * 7)
            end_date_ist = today_ist - timedelta(days=(i - 1) * 7)
            buckets.append(
                (
                    f"Week {5 - i}",
                    start_date_ist.astimezone(timezone.utc),
                    end_date_ist.astimezone(timezone.utc),
                )
            )

        pending_cnt = func.coalesce(
            func.sum(case((Orders.order_status.in_([OrderStatus.PENDING, OrderStatus.PARTIAL]), 1), else_=0)),
            0,
        )
        fulfilled_cnt = func.coalesce(func.sum(case((Orders.order_status == OrderStatus.FULFILLED, 1), else_=0)), 0)
        cancelled_cnt = func.coalesce(func.sum(case((Orders.order_status == OrderStatus.CANCELLED, 1), else_=0)), 0)
        total_rev = func.coalesce(
            func.sum(case((Orders.order_status == OrderStatus.FULFILLED, Orders.total), else_=0)),
            0,
        )

        week_cols = []
        for idx, (_label, start_utc, end_utc) in enumerate(buckets, start=1):
            week_cols.append(
                func.coalesce(
                    func.sum(
                        case(
                            (
                                and_(
                                    Orders.order_status == OrderStatus.FULFILLED,
                                    Orders.created_at >= start_utc,
                                    Orders.created_at < end_utc,
                                ),
                                Orders.total,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ).label(f"week_{idx}")
            )

        agg = (
            db.query(
                pending_cnt.label("pending"),
                fulfilled_cnt.label("fulfilled"),
                cancelled_cnt.label("cancelled"),
                total_rev.label("total_revenue"),
                *week_cols,
            )
            .filter(Orders.tenant_id == tenant_id)
            .one()
        )

        total_orders = int(agg.pending or 0) + int(agg.fulfilled or 0) + int(agg.cancelled or 0)

        revenue_series = []
        for idx, (label, _start, _end) in enumerate(buckets, start=1):
            revenue_series.append({"label": label, "value": float(getattr(agg, f"week_{idx}") or 0)})

        recent_orders_db = (
            db.query(Orders.id, Orders.order_number, Orders.customer_name, Orders.created_at, Orders.order_status, Orders.total)
            .filter(Orders.tenant_id == tenant_id)
            .order_by(Orders.created_at.desc())
            .limit(5)
            .all()
        )

        recent_orders = [
            {
                "id": r.id,
                "order_id": r.order_number,
                "customer_name": r.customer_name,
                "date": r.created_at.astimezone(IST).strftime("%Y-%m-%d"),
                "status": r.order_status.name,
                "total": float(r.total),
            }
            for r in recent_orders_db
        ]

        return {
            "cards": {
                "pending_orders": int(agg.pending or 0),
                "fulfilled_orders": int(agg.fulfilled or 0),
                "cancelled_orders": int(agg.cancelled or 0),
                "total_revenue": float(agg.total_revenue or 0),
            },
            "order_status": {
                "pending": int(agg.pending or 0),
                "fulfilled": int(agg.fulfilled or 0),
                "cancelled": int(agg.cancelled or 0),
                "total": total_orders,
            },
            "revenue_overview": {"days": 30, "series": revenue_series},
            "recent_orders": recent_orders,
        }

    return _overview_cache.get_or_set(cache_key, _compute)


@router.get("/profit-summary", response_model=ProfitSummaryResponse)
def get_dashboard_profit_summary(
    db: Session = Depends(get_db),
    current_user: TenantContext = Depends(admin_required),
):
    return profit_router.get_profit_summary(db=db, current_user=current_user)
