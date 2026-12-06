"""Order payments (amount received) + merge the two migration heads

Revision ID: d4e5f6a7b8c9
Revises: 8b3b7f2d2c11, c3c9a7b0a9ab
Create Date: 2026-12-06

- Merges the two branches that both started from b5d8a6193b2d
  (profit fields 8b3b7f2d2c11 and performance indexes c3c9a7b0a9ab).
- Adds orders.amount_paid and the order_payments table.
- Backfill: every order already marked PAID gets one payment row for its full
  total, so "amount paid" and "balance due" are correct for old orders.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "d4e5f6a7b8c9"
down_revision: Union[str, Sequence[str], None] = ("8b3b7f2d2c11", "c3c9a7b0a9ab")
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "orders",
        sa.Column("amount_paid", sa.Numeric(12, 2), nullable=False, server_default="0"),
    )

    op.create_table(
        "order_payments",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("order_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("orders.id", ondelete="CASCADE"), nullable=False),
        sa.Column("amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("received_by", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_order_payments_order_id", "order_payments", ["order_id"])
    op.create_index("ix_orders_customer_id", "orders", ["customer_id"])

    # Backfill: orders already marked PAID were paid in full.
    op.execute(
        """
        INSERT INTO order_payments (id, order_id, amount, note, created_at, updated_at)
        SELECT gen_random_uuid(), id, total, 'Marked paid before payment tracking', updated_at, updated_at
        FROM orders
        WHERE payment_status = 'PAID'
        """
    )
    op.execute("UPDATE orders SET amount_paid = total WHERE payment_status = 'PAID'")


def downgrade() -> None:
    op.drop_index("ix_orders_customer_id", table_name="orders")
    op.drop_index("ix_order_payments_order_id", table_name="order_payments")
    op.drop_table("order_payments")
    op.drop_column("orders", "amount_paid")
