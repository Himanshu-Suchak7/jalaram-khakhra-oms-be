"""Add logo_url to tenants

Revision ID: j0a1b2c3d4e5
Revises: i9a0b1c2d3e4
Create Date: 2026-12-17
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "j0a1b2c3d4e5"
down_revision: Union[str, Sequence[str], None] = "i9a0b1c2d3e4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("tenants", sa.Column("logo_url", sa.String(512), nullable=True))
    op.execute(
        """
        UPDATE tenants t
        SET logo_url = b.logo_url
        FROM business_settings b
        WHERE b.tenant_id = t.id AND b.logo_url IS NOT NULL AND t.logo_url IS NULL
        """
    )


def downgrade() -> None:
    op.drop_column("tenants", "logo_url")
