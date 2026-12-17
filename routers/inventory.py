from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import and_, case, func
from sqlalchemy.orm import Session

from core.logger import get_logger
from database.database import get_db
from database.database_models import (
    InventoryActions,
    InventoryTransactions,
    OrderItems,
    Orders,
    OrderStatus,
    Products,
)
from dependencies.auth import TenantContext, get_tenant_context
from dependencies.roles import admin_required
from schemas.pydantic_models import (
    InventoryItemsListResponse,
    InventorySummaryResponse,
    InventoryTransactionRequest,
    InventoryTransactionResponse,
)
from utils.ttl_cache import TTLCache

logger = get_logger(__name__)

router = APIRouter(prefix="/inventory", tags=["inventory"])

_summary_cache: TTLCache[dict] = TTLCache(ttl_seconds=10, maxsize=256)
_items_cache: TTLCache[dict] = TTLCache(ttl_seconds=5, maxsize=512)


@router.get("/summary", response_model=InventorySummaryResponse)
def get_inventory_summary(
    db: Session = Depends(get_db),
    current_user: TenantContext = Depends(get_tenant_context),
):
    tenant_id = current_user.tenant_id
    cache_key = ("inventory_summary_v3", str(tenant_id))

    def _compute() -> dict:
        stock_subq = (
            db.query(
                InventoryTransactions.product_id,
                func.sum(
                    case(
                        (InventoryTransactions.action == InventoryActions.ADD, InventoryTransactions.quantity_kg),
                        (InventoryTransactions.action == InventoryActions.DEDUCT, -InventoryTransactions.quantity_kg),
                        else_=0,
                    )
                ).label("stock"),
            )
            .filter(InventoryTransactions.tenant_id == tenant_id)
            .group_by(InventoryTransactions.product_id)
            .subquery()
        )

        reserved_subq = (
            db.query(
                OrderItems.product_id,
                func.sum(OrderItems.quantity_kg - OrderItems.delivered_kg).label("reserved"),
            )
            .join(Orders, Orders.id == OrderItems.order_id)
            .filter(
                Orders.tenant_id == tenant_id,
                OrderItems.tenant_id == tenant_id,
                Orders.order_status.in_([OrderStatus.PENDING, OrderStatus.PARTIAL]),
            )
            .group_by(OrderItems.product_id)
            .subquery()
        )

        stock_col = func.coalesce(stock_subq.c.stock, 0)
        reserved_col = func.coalesce(reserved_subq.c.reserved, 0)
        available_col = (stock_col - reserved_col).label("available_stock")

        agg = (
            db.query(
                func.count(Products.id).label("total_products"),
                func.coalesce(
                    func.sum(case((available_col == 0, 1), else_=0)),
                    0,
                ).label("out_of_stock_products"),
                func.coalesce(
                    func.sum(
                        case(
                            (
                                and_(
                                    available_col != 0,
                                    available_col <= Products.min_stock_kg,
                                ),
                                1,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ).label("low_stock_products"),
            )
            .outerjoin(stock_subq, Products.id == stock_subq.c.product_id)
            .outerjoin(reserved_subq, Products.id == reserved_subq.c.product_id)
            .filter(Products.tenant_id == tenant_id, Products.is_active == True)
            .one()
        )

        return {
            "total_products": int(agg.total_products or 0),
            "low_stock_products": int(agg.low_stock_products or 0),
            "out_of_stock_products": int(agg.out_of_stock_products or 0),
        }

    return _summary_cache.get_or_set(cache_key, _compute)


@router.get("/items", response_model=InventoryItemsListResponse)
def get_inventory_items(
    search: str = None,
    status: str = None,
    limit: int = Query(200, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: TenantContext = Depends(get_tenant_context),
):
    tenant_id = current_user.tenant_id
    is_admin = current_user.role == "admin"
    cache_key = (
        "inventory_items_v3",
        str(tenant_id),
        current_user.role,
        search or "",
        status or "",
        int(limit),
        int(offset),
    )

    def _compute() -> dict:
        stock_subq = (
            db.query(
                InventoryTransactions.product_id,
                func.sum(
                    case(
                        (InventoryTransactions.action == InventoryActions.ADD, InventoryTransactions.quantity_kg),
                        (InventoryTransactions.action == InventoryActions.DEDUCT, -InventoryTransactions.quantity_kg),
                        else_=0,
                    )
                ).label("stock"),
            )
            .filter(InventoryTransactions.tenant_id == tenant_id)
            .group_by(InventoryTransactions.product_id)
            .subquery()
        )

        reserved_subq = (
            db.query(
                OrderItems.product_id,
                func.sum(OrderItems.quantity_kg - OrderItems.delivered_kg).label("reserved"),
            )
            .join(Orders, Orders.id == OrderItems.order_id)
            .filter(
                Orders.tenant_id == tenant_id,
                OrderItems.tenant_id == tenant_id,
                Orders.order_status.in_([OrderStatus.PENDING, OrderStatus.PARTIAL]),
            )
            .group_by(OrderItems.product_id)
            .subquery()
        )

        stock_col = func.coalesce(stock_subq.c.stock, 0)
        reserved_col = func.coalesce(reserved_subq.c.reserved, 0)
        available_col = (stock_col - reserved_col).label("available_stock")

        stock_status_col = case(
            (available_col == 0, "OUT_OF_STOCK"),
            (available_col <= Products.min_stock_kg, "LOW_STOCK"),
            else_="OK",
        ).label("stock_status")

        query = (
            db.query(
                Products.id,
                Products.product_name,
                Products.price_per_kg,
                Products.cost_price_per_kg,
                Products.product_image,
                Products.min_stock_kg,
                Products.unit,
                available_col.label("available_stock"),
                stock_status_col,
            )
            .outerjoin(stock_subq, Products.id == stock_subq.c.product_id)
            .outerjoin(reserved_subq, Products.id == reserved_subq.c.product_id)
            .filter(Products.tenant_id == tenant_id, Products.is_active == True)
        )

        if search:
            query = query.filter(Products.product_name.ilike(f"%{search}%"))
        if status:
            query = query.filter(stock_status_col == status)

        rows = query.order_by(Products.product_name.asc()).limit(limit).offset(offset).all()

        data = [
            {
                "product_id": str(r.id),
                "product_name": r.product_name,
                "price_per_kg": float(r.price_per_kg),
                "has_cost_price": r.cost_price_per_kg is not None,
                "cost_price_per_kg": float(r.cost_price_per_kg)
                if (is_admin and r.cost_price_per_kg is not None)
                else None,
                "stock_kg": round(float(r.available_stock or 0), 2),
                "min_stock_kg": float(r.min_stock_kg),
                "status": r.stock_status,
                "image": r.product_image,
                "unit": r.unit,
            }
            for r in rows
        ]

        return {"message": "Inventory Items", "count": len(data), "data": data}

    return _items_cache.get_or_set(cache_key, _compute)


@router.post("/transactions", response_model=InventoryTransactionResponse, status_code=status.HTTP_201_CREATED)
def add_stock(
    payload: InventoryTransactionRequest,
    db: Session = Depends(get_db),
    current_user: TenantContext = Depends(admin_required),
):
    tenant_id = current_user.tenant_id
    product_id = payload.product_id
    requested_qty = payload.quantity_kg
    requested_action = payload.action

    if requested_qty is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Quantity is required")

    product = (
        db.query(Products)
        .filter(Products.id == product_id, Products.tenant_id == tenant_id)
        .first()
    )
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")

    onhand = (
        db.query(
            func.coalesce(
                func.sum(
                    case(
                        (InventoryTransactions.action == InventoryActions.ADD, InventoryTransactions.quantity_kg),
                        (InventoryTransactions.action == InventoryActions.DEDUCT, -InventoryTransactions.quantity_kg),
                        else_=0,
                    )
                ),
                0,
            )
        )
        .filter(
            InventoryTransactions.tenant_id == tenant_id,
            InventoryTransactions.product_id == product_id,
        )
        .scalar()
    ) or 0

    reserved = (
        db.query(func.coalesce(func.sum(OrderItems.quantity_kg - OrderItems.delivered_kg), 0))
        .join(Orders, Orders.id == OrderItems.order_id)
        .filter(
            Orders.tenant_id == tenant_id,
            OrderItems.tenant_id == tenant_id,
            OrderItems.product_id == product_id,
            Orders.order_status.in_([OrderStatus.PENDING, OrderStatus.PARTIAL]),
        )
        .scalar()
    ) or 0

    if requested_action == "adjust":
        delta = requested_qty - onhand
        if delta == 0:
            return {
                "message": "Stock already matches requested level",
                "transaction_id": "00000000-0000-0000-0000-000000000000",
                "product_id": str(product_id),
                "quantity_kg": 0.0,
            }
        action = InventoryActions.ADD if delta > 0 else InventoryActions.DEDUCT
        quantity = abs(delta)
        notes = payload.notes or f"Adjusted stock to {float(requested_qty)} {product.unit or 'kg'}"
    else:
        action = InventoryActions(requested_action)
        quantity = requested_qty
        notes = payload.notes or ("Manual stock added" if action == InventoryActions.ADD else "Manual stock deducted")

    if quantity <= 0:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Quantity must be greater than 0")

    if action == InventoryActions.DEDUCT:
        if onhand - quantity < 0:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Cannot deduct more than current stock")
        if (onhand - quantity) - reserved < 0:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Cannot deduct stock below reserved quantity for pending orders",
            )

    transaction = InventoryTransactions(
        tenant_id=tenant_id,
        product_id=product_id,
        action=action,
        quantity_kg=quantity,
        notes=notes,
    )
    db.add(transaction)
    db.commit()
    db.refresh(transaction)

    return {
        "message": "Inventory updated successfully",
        "transaction_id": str(transaction.id),
        "product_id": str(product_id),
        "quantity_kg": float(quantity),
    }
