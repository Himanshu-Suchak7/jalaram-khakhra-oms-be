"""Part deliveries: OrderStatus.PARTIAL, order_items.delivered_kg, order_deliveries, order_delivery_items

Revision ID: g7a8b9c0d1e2
Revises: f6a7b8c9d0e1
Create Date: 2026-12-17
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "g7a8b9c0d1e2"
down_revision: Union[str, Sequence[str], None] = "f6a7b8c9d0e1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE order_status ADD VALUE IF NOT EXISTS 'PARTIAL'")

    op.add_column(
        "order_items",
        sa.Column("delivered_kg", sa.Numeric(10, 2), nullable=False, server_default="0"),
    )

    op.execute(
        """
        UPDATE order_items
        SET delivered_kg = order_items.quantity_kg
        FROM orders
        WHERE orders.id = order_items.order_id
          AND orders.order_status = 'FULFILLED'
        """
    )

    op.create_table(
        "order_deliveries",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "order_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("orders.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column(
            "delivered_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )
    op.create_index("ix_order_deliveries_order_id", "order_deliveries", ["order_id"])

    op.create_table(
        "order_delivery_items",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "delivery_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("order_deliveries.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "order_item_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("order_items.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "product_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("products.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("quantity_kg", sa.Numeric(10, 2), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )
    op.create_index("ix_order_delivery_items_delivery_id", "order_delivery_items", ["delivery_id"])
    op.create_index("ix_order_delivery_items_order_item_id", "order_delivery_items", ["order_item_id"])

    op.execute("alter table order_deliveries enable row level security")
    op.execute("alter table order_delivery_items enable row level security")


def downgrade() -> None:
    op.drop_index("ix_order_delivery_items_order_item_id", table_name="order_delivery_items")
    op.drop_index("ix_order_delivery_items_delivery_id", table_name="order_delivery_items")
    op.drop_table("order_delivery_items")
    op.drop_index("ix_order_deliveries_order_id", table_name="order_deliveries")
    op.drop_table("order_deliveries")
    op.drop_column("order_items", "delivered_kg")
