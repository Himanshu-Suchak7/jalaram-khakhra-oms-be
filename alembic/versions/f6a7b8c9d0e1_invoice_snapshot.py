"""Frozen bills: orders.invoiced_at + orders.invoice_snapshot

Revision ID: f6a7b8c9d0e1
Revises: e5f6a7b8c9d0
Create Date: 2026-12-06

Delivered orders get their snapshot the first time their bill is opened
(see routers/orders.py _issue_invoice), so no data backfill is needed here.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "f6a7b8c9d0e1"
down_revision: Union[str, Sequence[str], None] = "e5f6a7b8c9d0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("orders", sa.Column("invoiced_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("orders", sa.Column("invoice_snapshot", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("orders", "invoice_snapshot")
    op.drop_column("orders", "invoiced_at")
