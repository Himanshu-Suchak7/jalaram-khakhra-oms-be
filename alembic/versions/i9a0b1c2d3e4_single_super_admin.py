"""Enforce at most one platform super-admin in the database

Revision ID: i9a0b1c2d3e4
Revises: h8a9b0c1d2e3
Create Date: 2026-12-17
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "i9a0b1c2d3e4"
down_revision: Union[str, Sequence[str], None] = "h8a9b0c1d2e3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_index(
        "uq_users_single_super_admin",
        "users",
        ["is_super_admin"],
        unique=True,
        postgresql_where=sa.text("is_super_admin IS TRUE"),
    )


def downgrade() -> None:
    op.drop_index("uq_users_single_super_admin", table_name="users")
