"""Turn on Row Level Security for every table in the public schema

Revision ID: a7b8c9d0e1f2
Revises: f6a7b8c9d0e1
Create Date: 2026-12-06

Why: Supabase exposes every public table through its REST API to anyone holding
the project's anon key. With RLS on and no policies, that API returns nothing.
The backend and the WhatsApp service connect as the database owner, which
bypasses RLS, so the app is unaffected. Files (storage.objects) are not touched.
"""

from typing import Sequence, Union

from alembic import op


revision: str = "a7b8c9d0e1f2"
down_revision: Union[str, Sequence[str], None] = "f6a7b8c9d0e1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        DO $$
        DECLARE t record;
        BEGIN
            FOR t IN SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND NOT rowsecurity LOOP
                EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', t.tablename);
            END LOOP;
        END $$;
        """
    )


def downgrade() -> None:
    # Leave RLS on: turning it off would re-open the tables to the public API.
    pass
