from decimal import Decimal, InvalidOperation

from fastapi import APIRouter, Query, status, HTTPException, Request, UploadFile
from fastapi.params import Depends
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile as StarletteUploadFile

from core.logger import get_logger
from database.database import get_db
from database.database_models import Products, ProductUnits
from dependencies.auth import get_current_user
from dependencies.roles import admin_required
from schemas.pydantic_models import AddProductModel, AddUnitModel, EditProductModel
from utils.storage import upload_image
from utils.ttl_cache import TTLCache

logger = get_logger(__name__)

router = APIRouter(prefix="/products", tags=["products"])

ALLOWED_IMAGE_TYPES = {"image/png", "image/jpeg", "image/jpg", "image/webp"}

_products_cache: TTLCache[dict] = TTLCache(ttl_seconds=5, maxsize=256)


def _extract_upload(field) -> UploadFile | None:
    if isinstance(field, UploadFile):
        return field
    if isinstance(field, StarletteUploadFile):
        return field  # pragma: no cover - type check guard
    return None


def _parse_price(value: str | None) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(value)
    except (InvalidOperation, ValueError):
        raise HTTPException(status_code=422, detail="Invalid product price")


def _validate_name(name: str | None, required: bool) -> str | None:
    if name is None or name == "":
        if required:
            raise HTTPException(status_code=422, detail="Product name is required")
        return None
    if len(name) < 2 or len(name) > 100:
        raise HTTPException(status_code=422, detail="Product name must be 2-100 characters")
    return name


def _validate_price(price: Decimal | None, required: bool) -> Decimal | None:
    if price is None:
        if required:
            raise HTTPException(status_code=422, detail="Product price is required")
        return None
    if price <= 0:
        raise HTTPException(status_code=422, detail="Product price must be greater than 0")
    return price


def _parse_cost(value: str | None) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(value)
    except (InvalidOperation, ValueError):
        raise HTTPException(status_code=422, detail="Invalid cost price")


def _validate_cost(cost: Decimal | None, required: bool) -> Decimal | None:
    if cost is None:
        if required:
            raise HTTPException(status_code=422, detail="Cost price is required")
        return None
    if cost < 0:
        raise HTTPException(status_code=422, detail="Cost price cannot be negative")
    return cost


def _upload_image_if_present(upload: UploadFile | None) -> str | None:
    if not upload:
        return None
    if upload.content_type not in ALLOWED_IMAGE_TYPES:
        raise HTTPException(
            status_code=400,
            detail="Invalid image type. Allowed: png, jpg, jpeg, webp",
        )
    return upload_image(upload, folder="products")


def _clean_unit(raw) -> str | None:
    """'  Piece ' -> 'piece'. None/empty -> None."""
    if raw is None or not isinstance(raw, str):
        return None
    name = " ".join(raw.split()).lower()
    if not name:
        return None
    if len(name) > 30:
        raise HTTPException(status_code=422, detail="Unit name is too long (max 30 characters)")
    return name


def _ensure_unit(db: Session, name: str) -> str:
    """The unit, added to the list if it is new."""
    if not db.query(ProductUnits.id).filter(ProductUnits.name == name).first():
        db.add(ProductUnits(name=name))
        db.flush()
    return name


@router.get("/units")
def list_units(db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    rows = db.query(ProductUnits.name).order_by(ProductUnits.name.asc()).all()
    names = [r.name for r in rows]
    if "kg" not in names:
        names.insert(0, "kg")
    return {"units": names}


@router.post("/units", status_code=status.HTTP_201_CREATED)
def add_unit(data: AddUnitModel, db: Session = Depends(get_db), current_user=Depends(admin_required)):
    name = _clean_unit(data.name)
    if not name:
        raise HTTPException(status_code=422, detail="Unit name is required")
    try:
        _ensure_unit(db, name)
        db.commit()
    except IntegrityError:  # added at the same moment by someone else
        db.rollback()
    return {"unit": name}


@router.get('/')
def get_products(
    limit: int = Query(200, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    logger.info(f"Fetching products list | requested_by={current_user['sub']}")

    is_admin = current_user.get("role") == "admin"
    cache_key = ("products_v2", "admin" if is_admin else "user", int(limit), int(offset))

    def _compute() -> dict:
        rows = (
            db.query(
                Products.id,
                Products.product_name,
                Products.price_per_kg,
                Products.cost_price_per_kg,
                Products.product_image,
                Products.is_active,
                Products.unit,
            )
            .filter(Products.is_active == True)
            .order_by(Products.product_name.asc())
            .limit(limit)
            .offset(offset)
            .all()
        )

        response = [
            {
                "id": str(product.id),
                "name": product.product_name,
                "price": product.price_per_kg,
                "has_cost_price": product.cost_price_per_kg is not None,
                "cost_price_per_kg": float(product.cost_price_per_kg)
                if (is_admin and product.cost_price_per_kg is not None)
                else None,
                "image": product.product_image,
                "is_active": product.is_active,
                "unit": product.unit,
            }
            for product in rows
        ]
        return {"products": response, "total": len(response)}

    result = _products_cache.get_or_set(cache_key, _compute)
    logger.info("Products list fetched successfully | count=%s", result.get("total"))
    return result


@router.post("/", status_code=status.HTTP_201_CREATED)
async def add_product(request: Request, db: Session = Depends(get_db), current_user=Depends(admin_required)):
    logger.info(f"Adding New Product | requested_by={current_user['sub']}")

    content_type = request.headers.get("content-type", "")
    if content_type.startswith("application/json"):
        payload = await request.json()
        data = AddProductModel(**payload)
        product_name = data.product_name
        product_price = data.product_price
        cost_price = _validate_cost(data.cost_price_per_kg, required=True)
        product_image = data.product_image
        unit = _clean_unit(data.unit)
    else:
        form = await request.form()
        raw_name = form.get("name") or form.get("product_name")
        raw_price = form.get("price") or form.get("product_price")
        raw_cost = form.get("cost_price_per_kg") or form.get("cost_price") or form.get("product_cost_price")
        raw_image = form.get("image") or form.get("product_image")

        upload = _extract_upload(raw_image)
        product_name = _validate_name(raw_name, required=True)
        product_price = _validate_price(_parse_price(raw_price), required=True)
        cost_price = _validate_cost(_parse_cost(raw_cost), required=True)

        product_image = None
        if upload:
            product_image = _upload_image_if_present(upload)
        elif isinstance(raw_image, str) and raw_image.strip():
            product_image = raw_image.strip()
        unit = _clean_unit(form.get("unit"))

    # Photo is optional: the app shows the Jalaram Bapa picture when there is none.
    existing_product = db.query(Products).filter(Products.product_name.ilike(product_name)).first()

    if existing_product:
        logger.warning(f"Product already exists | name={product_name}")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Product with this name already exists')

    product = Products(
        product_name=product_name,
        price_per_kg=product_price,
        cost_price_per_kg=cost_price,
        product_image=product_image or None,
        unit=_ensure_unit(db, unit or "kg"),
    )

    try:
        db.add(product)
        db.commit()
        db.refresh(product)
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Database Error while adding product')

    logger.info(f'Product created successfully | id={product.id}')

    return {
        "message": "Product created successfully",
        "product": {
            "id": str(product.id),
            "product_name": product.product_name,
            "product_price": product.price_per_kg,
            "cost_price_per_kg": product.cost_price_per_kg,
            "product_image": product.product_image,
            "is_active": product.is_active,
            "unit": product.unit,
        }
    }

@router.patch("/{product_id}", status_code=status.HTTP_200_OK)
async def edit_product(product_id: str, request: Request, db: Session = Depends(get_db),
                       current_user=Depends(admin_required)):
    logger.info(f"Product update initiated | product_id={product_id} | by_user={current_user['sub']}")

    product = db.query(Products).filter(Products.id == product_id).first()

    if not product:
        logger.warning(f"Product not found | product_id={product_id}")
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")

    if not product.is_active:
        logger.warning(f"Product is not active | product_id={product_id}")
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Inactive product")

    content_type = request.headers.get("content-type", "")
    if content_type.startswith("application/json"):
        payload = await request.json()
        data = EditProductModel(**payload)
        product_name = data.product_name
        product_price = data.product_price
        cost_price = _validate_cost(data.cost_price_per_kg, required=False)
        product_image = data.product_image
        unit = _clean_unit(data.unit)
    else:
        form = await request.form()
        raw_name = form.get("name") or form.get("product_name")
        raw_price = form.get("price") or form.get("product_price")
        raw_cost = form.get("cost_price_per_kg") or form.get("cost_price") or form.get("product_cost_price")
        raw_image = form.get("image") or form.get("product_image")

        upload = _extract_upload(raw_image)
        product_name = _validate_name(raw_name, required=False)
        product_price = _validate_price(_parse_price(raw_price), required=False)
        cost_price = _validate_cost(_parse_cost(raw_cost), required=False)

        product_image = None
        if upload:
            product_image = _upload_image_if_present(upload)
        elif isinstance(raw_image, str) and raw_image.strip():
            product_image = raw_image.strip()
        unit = _clean_unit(form.get("unit"))

    if product_name is not None:
        existing = db.query(Products).filter(
            Products.product_name.ilike(product_name),
            Products.id != product.id
        ).first()

        if existing:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Product with this name already exists"
            )

        product.product_name = product_name

    if product_price is not None:
        product.price_per_kg = product_price

    if cost_price is not None:
        product.cost_price_per_kg = cost_price

    if product_image is not None:
        product.product_image = product_image

    if unit is not None:
        product.unit = _ensure_unit(db, unit)

    try:
        db.commit()
        db.refresh(product)
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Database error while updating product"
        )

    logger.info(f"Customer updated successfully | product_id={product.id}")
    return {
        "message": "Product updated successfully",
        "product": {
            "id": str(product.id),
            "product_name": product.product_name,
            "product_price": product.price_per_kg,
            "cost_price_per_kg": product.cost_price_per_kg,
            "unit": product.unit,
        }
    }

@router.delete("/{product_id}", status_code=status.HTTP_200_OK)
def delete_product(product_id: str, db: Session = Depends(get_db), current_user=Depends(admin_required)):
    logger.warning(f"Soft delete product request | target_product={product_id}")
    product = db.query(Products).filter(Products.id == product_id).first()
    if not product:
        logger.warning(f"Delete product failed | reason=product_not_found | product_id={product_id}")
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")

    if not product.is_active:
        return {
            "message": "Product already deactivated/deleted",
        }
    product.is_active = False
    try:
        db.commit()
        db.refresh(product)
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Database error while deleting product"
        )
    logger.info(f"Product soft deleted | product_id={product.id} | by_user={current_user['sub']}")

    return {
        "message": "Product deleted/deactivated successfully",
        "product": {
            "id": str(product.id),
            "product_name": product.product_name,
        }
    }

@router.post('/{product_id}/min-stock', status_code=status.HTTP_200_OK)
def update_min_stock(product_id: str, payload: dict, db: Session = Depends(get_db), _admin=Depends(admin_required)):
    try:
        logger.info(f"Product minimum stock update initiated | product_id={product_id}")
        min_stock = payload.get("min_stock_kg")

        if min_stock is None:
            logger.warning(f"Min stock missing | product_id={product_id}")
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Minimum stock is required')

        if float(min_stock) < 0:
            logger.warning(f"Invalid min stock (negative) | product_id={product_id} | value={min_stock}")
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Minimum stock cannot be negative')

        product = db.query(Products).filter(Products.id == product_id).first()

        if not product:
            logger.warning(f"Product not found | product_id={product_id}")
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")

        old_value = product.min_stock_kg
        product.min_stock_kg = min_stock

        db.commit()
        db.refresh(product)

        logger.info(
            f"Min stock updated successfully | product_id={product_id} | old={old_value} | new={min_stock}"
        )

        return {
            "message": "Product minimum stock updated successfully",
            "product_id": str(product.id),
            "min_stock_kg": float(product.min_stock_kg),
        }
    except HTTPException:
        # 🔥 Important: re-raise without logging again
        raise

    except Exception as e:
        logger.error(
            f"Error updating min stock | product_id={product_id}",
            exc_info=True
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail='Failed to update minimum stock'
        )
