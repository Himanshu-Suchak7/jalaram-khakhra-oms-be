"""Product units: products.unit, order_items.unit and the product_units list

Revision ID: b8c9d0e1f2a3
Revises: a7b8c9d0e1f2
Create Date: 2026-12-12

Existing products and order lines become "kg" (what they always were).
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "b8c9d0e1f2a3"
down_revision: Union[str, Sequence[str], None] = "a7b8c9d0e1f2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "product_units",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("name", sa.String(30), nullable=False, unique=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )
    # Not readable through Supabase's public REST API (same as every other table).
    op.execute("ALTER TABLE product_units ENABLE ROW LEVEL SECURITY")
    op.execute("INSERT INTO product_units (name) VALUES ('kg')")
    op.add_column("products", sa.Column("unit", sa.String(30), nullable=False, server_default="kg"))
    op.add_column("order_items", sa.Column("unit", sa.String(30), nullable=False, server_default="kg"))


def downgrade() -> None:
    op.drop_column("order_items", "unit")
    op.drop_column("products", "unit")
    op.drop_table("product_units")
