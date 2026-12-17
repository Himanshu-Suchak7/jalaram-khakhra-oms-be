import uuid

from sqlalchemy import text
from sqlalchemy.orm import Session

from database.database_models import Orders
from utils.timezone import now_ist


def generate_order_number(db: Session, tenant_id: uuid.UUID) -> str:
    """
    Generates a tenant-scoped order number in format: ORD-YYMM-####
    Example: ORD-2604-0001
    """
    now = now_ist()
    prefix = f"ORD-{now.strftime('%y%m')}-"

    # Advisory lock scoped by (tenant_id, doc_type, prefix) to prevent concurrent clashes.
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"{tenant_id}:order:{prefix}"})

    last_order = (
        db.query(Orders.order_number)
        .filter(Orders.tenant_id == tenant_id, Orders.order_number.like(f"{prefix}%"))
        .order_by(Orders.order_number.desc())
        .first()
    )

    if last_order and last_order[0]:
        last_num = int(last_order[0].split("-")[-1])
        new_num = last_num + 1
    else:
        new_num = 1

    return f"{prefix}{new_num:04d}"
