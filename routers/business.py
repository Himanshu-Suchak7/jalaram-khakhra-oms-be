from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.params import Depends
from sqlalchemy.orm import Session
from starlette import status

from core.logger import get_logger
from database.database import get_db
from database.database_models import BusinessSettings, Tenants
from dependencies.auth import TenantContext, get_tenant_context
from dependencies.roles import admin_required
from utils.audit import record_audit_log
from utils.storage import upload_image
from utils.ttl_cache import TTLCache

logger = get_logger(__name__)
router = APIRouter(prefix="/business", tags=["Business"])

ALLOWED_IMAGE_TYPES = {"image/png", "image/jpeg", "image/jpg", "image/webp"}

_business_cache: TTLCache[dict] = TTLCache(ttl_seconds=30, maxsize=256)


def _serialize_business(business: BusinessSettings, ctx: TenantContext, tenant_logo_url: str | None = None) -> dict:
    return {
        "id": str(business.id),
        "tenant_id": str(business.tenant_id),
        "tenant_name": ctx.tenant_name,
        "tenant_slug": ctx.tenant_slug,
        "business_name": business.business_name,
        "business_address": business.business_address,
        "business_phone_number": business.business_phone_number,
        "business_email": business.business_email,
        "gst_number": business.gst_number,
        "upi_id": business.upi_id,
        "upi_qr_image": business.upi_qr_image,
        "logo_url": business.logo_url or tenant_logo_url,
        "tax_rate": float(business.tax_rate),
        "shipping_rate": float(business.shipping_rate),
    }


@router.get("/")
def get_business(db: Session = Depends(get_db), ctx: TenantContext = Depends(get_tenant_context)):
    def _compute() -> dict:
        business = db.query(BusinessSettings).filter(BusinessSettings.tenant_id == ctx.tenant_id).first()
        if not business:
            raise HTTPException(status_code=404, detail="Business details not configured")
        tenant = db.query(Tenants).filter(Tenants.id == ctx.tenant_id).first()
        return _serialize_business(business, ctx, tenant.logo_url if tenant else None)

    return _business_cache.get_or_set(("business_v2", str(ctx.tenant_id)), _compute)


@router.post("/", status_code=status.HTTP_201_CREATED)
def create_business(
    business_name: str = Form(...),
    business_address: str = Form(...),
    business_phone_number: str = Form(...),
    upi_id: str = Form(...),
    upi_qr_image: UploadFile = File(...),
    logo: UploadFile | None = File(None),
    business_email: str | None = Form(None),
    gst_number: str | None = Form(None),
    tax_rate: float = Form(18.0),
    shipping_rate: float = Form(15.0),
    db: Session = Depends(get_db),
    ctx: TenantContext = Depends(admin_required),
):
    existing_business = db.query(BusinessSettings).filter(BusinessSettings.tenant_id == ctx.tenant_id).first()
    if existing_business:
        raise HTTPException(status_code=400, detail="Business details already exists")

    if upi_qr_image.content_type not in ALLOWED_IMAGE_TYPES:
        raise HTTPException(status_code=400, detail="Invalid image type")

    qr_url = upload_image(upi_qr_image, folder="qr-codes", tenant_id=ctx.tenant_id)
    tenant = db.query(Tenants).filter(Tenants.id == ctx.tenant_id).first()

    logo_url = tenant.logo_url if tenant else None
    if logo:
        if logo.content_type not in ALLOWED_IMAGE_TYPES:
            raise HTTPException(status_code=400, detail="Invalid logo image type")
        logo_url = upload_image(logo, folder="branding", tenant_id=ctx.tenant_id)

    business = BusinessSettings(
        tenant_id=ctx.tenant_id,
        business_name=business_name.strip(),
        business_address=business_address.strip(),
        business_phone_number=business_phone_number.strip(),
        business_email=str(business_email).strip() if business_email else None,
        gst_number=gst_number.strip() if gst_number else None,
        upi_id=upi_id.strip(),
        upi_qr_image=qr_url,
        logo_url=logo_url,
        tax_rate=tax_rate,
        shipping_rate=shipping_rate,
    )
    db.add(business)
    if tenant:
        tenant.name = business.business_name
        if logo_url:
            tenant.logo_url = logo_url

    record_audit_log(
        db,
        action="business.create",
        resource_type="business_settings",
        resource_id=business.id,
        tenant_id=ctx.tenant_id,
        actor_user_id=ctx.user_id,
    )
    db.commit()
    db.refresh(business)

    return {
        "message": "Business details added successfully",
        "business": _serialize_business(business, ctx, tenant.logo_url if tenant else None),
    }


@router.patch("/", status_code=status.HTTP_200_OK)
def update_business(
    business_name: str | None = Form(None),
    business_address: str | None = Form(None),
    business_phone_number: str | None = Form(None),
    upi_id: str | None = Form(None),
    upi_qr_image: UploadFile | None = File(None),
    logo: UploadFile | None = File(None),
    business_email: str | None = Form(None),
    gst_number: str | None = Form(None),
    tax_rate: float | None = Form(None),
    shipping_rate: float | None = Form(None),
    db: Session = Depends(get_db),
    ctx: TenantContext = Depends(admin_required),
):
    business = db.query(BusinessSettings).filter(BusinessSettings.tenant_id == ctx.tenant_id).first()
    if not business:
        raise HTTPException(status_code=404, detail="Business details not configured")

    tenant = db.query(Tenants).filter(Tenants.id == ctx.tenant_id).first()

    if business_name is not None:
        business.business_name = business_name.strip()
        if tenant:
            tenant.name = business.business_name
    if business_address is not None:
        business.business_address = business_address.strip()
    if business_phone_number is not None:
        business.business_phone_number = business_phone_number.strip()
    if business_email is not None:
        business.business_email = business_email.strip() or None
    if gst_number is not None:
        business.gst_number = gst_number.strip() or None
    if upi_id is not None:
        business.upi_id = upi_id.strip()
    if upi_qr_image:
        if upi_qr_image.content_type not in ALLOWED_IMAGE_TYPES:
            raise HTTPException(status_code=400, detail="Invalid QR image type")
        business.upi_qr_image = upload_image(upi_qr_image, folder="qr-codes", tenant_id=ctx.tenant_id)
    if logo:
        if logo.content_type not in ALLOWED_IMAGE_TYPES:
            raise HTTPException(status_code=400, detail="Invalid logo image type")
        business.logo_url = upload_image(logo, folder="branding", tenant_id=ctx.tenant_id)
        if tenant:
            tenant.logo_url = business.logo_url
    if tax_rate is not None:
        business.tax_rate = tax_rate
    if shipping_rate is not None:
        business.shipping_rate = shipping_rate

    record_audit_log(
        db,
        action="business.update",
        resource_type="business_settings",
        resource_id=business.id,
        tenant_id=ctx.tenant_id,
        actor_user_id=ctx.user_id,
    )
    db.commit()
    db.refresh(business)

    return {
        "message": "Business details updated successfully",
        "business": _serialize_business(business, ctx, tenant.logo_url if tenant else None),
    }
