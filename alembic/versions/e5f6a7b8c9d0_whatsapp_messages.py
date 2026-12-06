"""WhatsApp messages log (bills sent from the shop number)

Revision ID: e5f6a7b8c9d0
Revises: d4e5f6a7b8c9
Create Date: 2026-12-06
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "e5f6a7b8c9d0"
down_revision: Union[str, Sequence[str], None] = "d4e5f6a7b8c9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "whatsapp_messages",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("order_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("orders.id", ondelete="CASCADE"), nullable=True),
        sa.Column("phone", sa.String(20), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False, server_default="bill"),
        sa.Column("status", sa.String(20), nullable=False, server_default="sending"),
        sa.Column("wa_message_id", sa.String(64), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("sent_by", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("sent_by_name", sa.String(100), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )
    op.create_index("ix_whatsapp_messages_order_id", "whatsapp_messages", ["order_id"])
    op.create_index("ix_whatsapp_messages_wa_message_id", "whatsapp_messages", ["wa_message_id"])
    # Not readable through Supabase's public REST API.
    op.execute("alter table whatsapp_messages enable row level security")


def downgrade() -> None:
    op.drop_index("ix_whatsapp_messages_wa_message_id", table_name="whatsapp_messages")
    op.drop_index("ix_whatsapp_messages_order_id", table_name="whatsapp_messages")
    op.drop_table("whatsapp_messages")
