from types import SimpleNamespace

from fastapi import APIRouter, HTTPException, Query, status
from fastapi.params import Depends
from sqlalchemy import or_, func, case
from sqlalchemy.orm import Session

from core.logger import get_logger
from database.database import get_db
from routers.catalogue import catalogue_sends_for_phone
from database.database_models import Customers, Orders, OrderStatus
from dependencies.auth import get_current_user
from dependencies.roles import admin_required
from schemas.pydantic_models import CreateCustomerModel, EditCustomerModel
from utils.ttl_cache import TTLCache

logger = get_logger(__name__)

router = APIRouter(prefix="/customers", tags=["Customers"])

_customers_cache: TTLCache[dict] = TTLCache(ttl_seconds=5, maxsize=256)


def _summary_subquery(db: Session):
    """Per-customer khata: orders, billed, received, due, last order (cancelled orders excluded)."""
    active = Orders.order_status != OrderStatus.CANCELLED
    return (
        db.query(
            Orders.customer_id.label("customer_id"),
            func.count(Orders.id).filter(active).label("orders_count"),
            func.coalesce(func.sum(case((active, Orders.total), else_=0)), 0).label("total_billed"),
            func.coalesce(func.sum(case((active, Orders.amount_paid), else_=0)), 0).label("total_paid"),
            func.count(Orders.id).filter(
                Orders.order_status.in_([OrderStatus.PENDING, OrderStatus.PARTIAL])
            ).label("pending_orders"),
            func.max(Orders.created_at).label("last_order_at"),
        )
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


@router.get('/')
def get_customers(
        limit: int = Query(200, ge=1, le=500),
        offset: int = Query(0, ge=0),
        db: Session = Depends(get_db),
        current_user=Depends(get_current_user)
):
    logger.info(f"Fetching Customers list | requested_by={current_user['sub']}")

    cache_key = ("customers_v3", int(limit), int(offset))

    def _compute() -> dict:
        summary = _summary_subquery(db)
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
            .filter(Customers.is_active == True)
            # Most recently ordered first (new customers without orders after them).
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

    result = _customers_cache.get_or_set(cache_key, _compute)
    logger.info("Fetched Customers list successfully | count=%s", result.get("total"))
    return result


@router.post("/")
def create_customer(data: CreateCustomerModel, db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    logger.info(f"Creating new customer | requested_by={current_user['sub']}")

    existing_phone_number = db.query(Customers).filter(
        Customers.customer_phone_number == data.customer_phone_number).first()
    if existing_phone_number:
        logger.warning(f"Create customer failed | reason=phone_exists | phone={data.customer_phone_number}")
        raise HTTPException(status_code=400, detail="Customer with this phone number already exists")

    new_customer = Customers(
        customer_name=data.customer_name,
        customer_phone_number=data.customer_phone_number,
        customer_address=data.customer_address,
        customer_city=data.customer_city,
        is_active=True,
    )

    db.add(new_customer)
    db.commit()
    db.refresh(new_customer)
    logger.info(f"Customer created successfully | customer_id={new_customer.id}")

    return {
        "message": "Customer created successfully",
        "customer": {
            "id": str(new_customer.id),
            "customer_name": new_customer.customer_name,
            "customer_phone_number": new_customer.customer_phone_number,
            "customer_address": new_customer.customer_address,
            "customer_city": new_customer.customer_city,
            "is_active": new_customer.is_active,
        }
    }


@router.get('/{customer_id}', status_code=status.HTTP_200_OK)
def get_customer(customer_id: str, db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    logger.info(f"Fetching customer | customer_id={customer_id}")
    customer = db.query(Customers).filter(Customers.id == customer_id).first()
    if not customer:
        # Edge case: user deleted after token issued
        logger.warning(f"Customer not found | customer_id={customer_id}")
        raise HTTPException(status_code=404, detail="Customer not found")

    if not customer.is_active:
        logger.warning(f"Tried to access inactive customer | customer_id={customer_id}")
        raise HTTPException(status_code=403, detail="Inactive customer")

    summary = _summary_subquery(db)
    row = db.query(summary).filter(summary.c.customer_id == customer.id).first()

    return {
        "id": str(customer.id),
        "customer_name": customer.customer_name,
        "customer_phone_number": customer.customer_phone_number,
        "customer_address": customer.customer_address,
        "customer_city": customer.customer_city,
        "is_active": customer.is_active,
        **_summary_fields(row or _NO_ORDERS),
        "catalogue_sent": catalogue_sends_for_phone(db, customer.customer_phone_number),
    }


@router.delete("/{customer_id}", status_code=status.HTTP_200_OK)
def delete_customer(customer_id: str, db: Session = Depends(get_db), current_user=Depends(admin_required)):
    logger.warning(f"Soft delete customer request | target_customer={customer_id} | by_user={current_user['sub']}")
    customer = db.query(Customers).filter(Customers.id == customer_id).first()
    if not customer:
        logger.warning(f"Delete customer failed | reason=customer_not_found | customer_id={customer_id}")
        raise HTTPException(status_code=404, detail="Customer not found")

    if not customer.is_active:
        return {
            "message": "Customer already deactivated/deleted"
        }
    customer.is_active = False
    db.commit()
    logger.warning(f"Customer soft deleted | customer_id={customer.id} | by_user={current_user['sub']}")

    return {
        "message": "Customer deleted/deactivated successfully",
        "customer": {
            "id": str(customer.id),
            "customer_name": customer.customer_name,
            "customer_phone_number": customer.customer_phone_number,
        }
    }


@router.patch("/{customer_id}", status_code=status.HTTP_200_OK)
def edit_customer(customer_id: str, data: EditCustomerModel, db: Session = Depends(get_db),
                  current_user=Depends(admin_required)):
    user_id = current_user['sub']
    logger.info(f"Customer update initiated | customer_id={customer_id} | by_user={user_id}")

    customer = db.query(Customers).filter(Customers.id == customer_id).first()

    if not customer:
        logger.warning(f"Customer not found | customer_id={customer_id}")
        raise HTTPException(status_code=404, detail="Customer not found")

    if not customer.is_active:
        logger.warning(f"Customer is not active | customer_id={customer_id}")
        raise HTTPException(status_code=403, detail="Inactive customer")

    if data.customer_phone_number:
        existing = db.query(Customers).filter(Customers.id != customer_id,
                                              or_(
                                                  Customers.customer_phone_number == data.customer_phone_number
                                                  if data.customer_phone_number else False
                                              )).first()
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

    logger.info(f"Customer updated successfully | customer_id={customer.id}")
    return {
        "message": "Customer updated successfully",
        "customer": {
            "id": str(customer.id),
            "customer_name": customer.customer_name,
            "customer_phone_number": customer.customer_phone_number,
            "customer_address": customer.customer_address,
            "customer_city": customer.customer_city,
        }
    }
