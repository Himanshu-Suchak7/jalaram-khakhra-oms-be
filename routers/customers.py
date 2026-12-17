from types import SimpleNamespace

from fastapi import APIRouter, HTTPException, Query, status
from fastapi.params import Depends
from sqlalchemy import case, func
from sqlalchemy.orm import Session

from core.logger import get_logger
from database.database import get_db
from database.database_models import Customers, Orders, OrderStatus
from dependencies.auth import TenantContext, get_tenant_context
from dependencies.roles import admin_required
from routers.catalogue import catalogue_sends_for_phone
from schemas.pydantic_models import CreateCustomerModel, EditCustomerModel
from utils.ttl_cache import TTLCache

logger = get_logger(__name__)

router = APIRouter(prefix="/customers", tags=["Customers"])

_customers_cache: TTLCache[dict] = TTLCache(ttl_seconds=5, maxsize=512)


def _summary_subquery(db: Session, tenant_id):
    """Per-customer khata within a single tenant (cancelled orders excluded)."""
    active = Orders.order_status != OrderStatus.CANCELLED
    return (
        db.query(
            Orders.customer_id.label("customer_id"),
            func.count(Orders.id).filter(active).label("orders_count"),
            func.coalesce(func.sum(case((active, Orders.total), else_=0)), 0).label("total_billed"),
            func.coalesce(func.sum(case((active, Orders.amount_paid), else_=0)), 0).label("total_paid"),
            func.count(Orders.id)
            .filter(Orders.order_status.in_([OrderStatus.PENDING, OrderStatus.PARTIAL]))
            .label("pending_orders"),
            func.max(Orders.created_at).label("last_order_at"),
        )
        .filter(Orders.tenant_id == tenant_id)
        .group_by(Orders.customer_id)
        .subquery()
    )


_NO_ORDERS = SimpleNamespace(orders_count=0, pending_orders=0, total_billed=0, total_paid=0, last_order_at=None)


def _summary_fields(row) -> dict:
    billed = float(row.total_billed or 0)
    paid = float(row.total_paid or 0)
    return {
        "orders_count": int(row.orders_count or 0),
        "pending_orders": int(row.pending_orders or 0),
        "total_billed": round(billed, 2),
        "total_paid": round(paid, 2),
        "balance_due": round(max(0.0, billed - paid), 2),
        "last_order_at": row.last_order_at.isoformat() if row.last_order_at else None,
    }


@router.get("/")
def get_customers(
    limit: int = Query(200, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    ctx: TenantContext = Depends(get_tenant_context),
):
    cache_key = ("customers_v4", str(ctx.tenant_id), int(limit), int(offset))

    def _compute() -> dict:
        summary = _summary_subquery(db, ctx.tenant_id)
        customers = (
            db.query(
                Customers.id,
                Customers.customer_name,
                Customers.customer_phone_number,
                Customers.customer_address,
                Customers.customer_city,
                Customers.is_active,
                summary.c.orders_count,
                summary.c.pending_orders,
                summary.c.total_billed,
                summary.c.total_paid,
                summary.c.last_order_at,
            )
            .outerjoin(summary, summary.c.customer_id == Customers.id)
            .filter(Customers.tenant_id == ctx.tenant_id, Customers.is_active == True)
            .order_by(summary.c.last_order_at.desc().nulls_last(), Customers.created_at.desc())
            .limit(limit)
            .offset(offset)
            .all()
        )

        response = [
            {
                "id": str(customer.id),
                "customer_name": customer.customer_name,
                "customer_phone_number": customer.customer_phone_number,
                "customer_address": customer.customer_address,
                "customer_city": customer.customer_city,
                "is_active": customer.is_active,
                **_summary_fields(customer),
            }
            for customer in customers
        ]
        return {"customers": response, "total": len(response)}

    return _customers_cache.get_or_set(cache_key, _compute)


@router.post("/")
def create_customer(
    data: CreateCustomerModel,
    db: Session = Depends(get_db),
    ctx: TenantContext = Depends(get_tenant_context),
):
    existing_phone_number = (
        db.query(Customers)
        .filter(
            Customers.tenant_id == ctx.tenant_id,
            Customers.customer_phone_number == data.customer_phone_number,
        )
        .first()
    )
    if existing_phone_number:
        raise HTTPException(status_code=400, detail="Customer with this phone number already exists")

    new_customer = Customers(
        tenant_id=ctx.tenant_id,
        customer_name=data.customer_name,
        customer_phone_number=data.customer_phone_number,
        customer_address=data.customer_address,
        customer_city=data.customer_city,
        is_active=True,
    )

    db.add(new_customer)
    db.commit()
    db.refresh(new_customer)

    return {
        "message": "Customer created successfully",
        "customer": {
            "id": str(new_customer.id),
            "customer_name": new_customer.customer_name,
            "customer_phone_number": new_customer.customer_phone_number,
            "customer_address": new_customer.customer_address,
            "customer_city": new_customer.customer_city,
            "is_active": new_customer.is_active,
        },
    }


@router.get("/{customer_id}", status_code=status.HTTP_200_OK)
def get_customer(
    customer_id: str,
    db: Session = Depends(get_db),
    ctx: TenantContext = Depends(get_tenant_context),
):
    customer = (
        db.query(Customers)
        .filter(Customers.id == customer_id, Customers.tenant_id == ctx.tenant_id)
        .first()
    )
    if not customer:
        raise HTTPException(status_code=404, detail="Customer not found")

    if not customer.is_active:
        raise HTTPException(status_code=403, detail="Inactive customer")

    summary = _summary_subquery(db, ctx.tenant_id)
    row = db.query(summary).filter(summary.c.customer_id == customer.id).first()

    return {
        "id": str(customer.id),
        "customer_name": customer.customer_name,
        "customer_phone_number": customer.customer_phone_number,
        "customer_address": customer.customer_address,
        "customer_city": customer.customer_city,
        "is_active": customer.is_active,
        **_summary_fields(row or _NO_ORDERS),
        "catalogue_sent": catalogue_sends_for_phone(db, ctx.tenant_id, customer.customer_phone_number),
    }


@router.delete("/{customer_id}", status_code=status.HTTP_200_OK)
def delete_customer(
    customer_id: str,
    db: Session = Depends(get_db),
    ctx: TenantContext = Depends(admin_required),
):
    customer = (
        db.query(Customers)
        .filter(Customers.id == customer_id, Customers.tenant_id == ctx.tenant_id)
        .first()
    )
    if not customer:
        raise HTTPException(status_code=404, detail="Customer not found")

    if not customer.is_active:
        return {"message": "Customer already deactivated/deleted"}
    customer.is_active = False
    db.commit()

    return {
        "message": "Customer deleted/deactivated successfully",
        "customer": {
            "id": str(customer.id),
            "customer_name": customer.customer_name,
            "customer_phone_number": customer.customer_phone_number,
        },
    }


@router.patch("/{customer_id}", status_code=status.HTTP_200_OK)
def edit_customer(
    customer_id: str,
    data: EditCustomerModel,
    db: Session = Depends(get_db),
    ctx: TenantContext = Depends(admin_required),
):
    customer = (
        db.query(Customers)
        .filter(Customers.id == customer_id, Customers.tenant_id == ctx.tenant_id)
        .first()
    )
    if not customer:
        raise HTTPException(status_code=404, detail="Customer not found")
    if not customer.is_active:
        raise HTTPException(status_code=403, detail="Inactive customer")

    if data.customer_phone_number:
        existing = (
            db.query(Customers)
            .filter(
                Customers.tenant_id == ctx.tenant_id,
                Customers.id != customer_id,
                Customers.customer_phone_number == data.customer_phone_number,
            )
            .first()
        )
        if existing:
            raise HTTPException(status_code=400, detail="Customer with this phone number already exists")

    if data.customer_phone_number is not None:
        customer.customer_phone_number = data.customer_phone_number
    if data.customer_name is not None:
        customer.customer_name = data.customer_name
    if data.customer_address is not None:
        customer.customer_address = data.customer_address
    if data.customer_city is not None:
        customer.customer_city = data.customer_city

    db.commit()
    db.refresh(customer)

    return {
        "message": "Customer updated successfully",
        "customer": {
            "id": str(customer.id),
            "customer_name": customer.customer_name,
            "customer_phone_number": customer.customer_phone_number,
            "customer_address": customer.customer_address,
            "customer_city": customer.customer_city,
        },
    }
