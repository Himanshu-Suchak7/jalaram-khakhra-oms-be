import uuid

from sqlalchemy import text
from sqlalchemy.orm import Session

from database.database_models import Orders
from utils.timezone import now_ist


def generate_invoice_number(db: Session, tenant_id: uuid.UUID) -> str:
    """
    Generates a tenant-scoped invoice number in format: INV-YY-MM-####
    Example: INV-26-04-0005. Resets monthly per tenant.
    """
    now = now_ist()
    prefix = f"INV-{now.strftime('%y-%m')}-"

    db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"{tenant_id}:invoice:{prefix}"})

    last_order = (
        db.query(Orders.invoice_number)
        .filter(Orders.tenant_id == tenant_id, Orders.invoice_number.like(f"{prefix}%"))
        .order_by(Orders.invoice_number.desc())
        .first()
    )

    if last_order and last_order[0]:
        try:
            last_num = int(last_order[0].split("-")[-1])
            new_num = last_num + 1
        except ValueError:
            new_num = 1
    else:
        new_num = 1

    return f"{prefix}{new_num:04d}"
