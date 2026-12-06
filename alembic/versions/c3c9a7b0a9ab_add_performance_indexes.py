"""Add performance indexes

Revision ID: c3c9a7b0a9ab
Revises: b5d8a6193b2d
Create Date: 2026-04-27

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "c3c9a7b0a9ab"
down_revision: Union[str, Sequence[str], None] = "b5d8a6193b2d"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_index("ix_inventory_transactions_product_id", "inventory_transactions", ["product_id"], unique=False)

    op.create_index("ix_order_items_order_id", "order_items", ["order_id"], unique=False)
    op.create_index("ix_order_items_product_id", "order_items", ["product_id"], unique=False)

    op.create_index("ix_orders_created_at", "orders", ["created_at"], unique=False)
    op.create_index("ix_orders_order_status_created_at", "orders", ["order_status", "created_at"], unique=False)
    op.create_index("ix_orders_payment_status_created_at", "orders", ["payment_status", "created_at"], unique=False)

    op.create_index("ix_products_is_active", "products", ["is_active"], unique=False)
    op.create_index("ix_customers_is_active", "customers", ["is_active"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_customers_is_active", table_name="customers")
    op.drop_index("ix_products_is_active", table_name="products")

    op.drop_index("ix_orders_payment_status_created_at", table_name="orders")
    op.drop_index("ix_orders_order_status_created_at", table_name="orders")
    op.drop_index("ix_orders_created_at", table_name="orders")

    op.drop_index("ix_order_items_product_id", table_name="order_items")
    op.drop_index("ix_order_items_order_id", table_name="order_items")

    op.drop_index("ix_inventory_transactions_product_id", table_name="inventory_transactions")

