"""Multi-tenant foundation: tenants, memberships, sessions, audit logs, composite FKs, and RLS

Revision ID: h8a9b0c1d2e3
Revises: b8c9d0e1f2a3, g7a8b9c0d1e2
Create Date: 2026-12-17
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "h8a9b0c1d2e3"
down_revision: Union[str, Sequence[str], None] = ("b8c9d0e1f2a3", "g7a8b9c0d1e2")
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


TENANT_SCOPED_TABLES = (
    "business_settings",
    "products",
    "product_units",
    "customers",
    "orders",
    "order_items",
    "order_payments",
    "order_deliveries",
    "order_delivery_items",
    "inventory_transactions",
    "whatsapp_messages",
)

PLATFORM_TABLES = (
    "tenants",
    "users",
    "tenant_memberships",
    "auth_sessions",
    "audit_logs",
    "tenant_whatsapp_sessions",
)


def upgrade() -> None:
    # 1. Create platform & multi-tenant master tables
    op.create_table(
        "tenants",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("slug", sa.String(100), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default="true"),
        sa.Column("whatsapp_enabled", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )
    op.create_index("ix_tenants_slug", "tenants", ["slug"], unique=True)

    op.create_table(
        "tenant_memberships",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column(
            "role",
            postgresql.ENUM("ADMIN", "USER", name="user_role", create_type=False),
            nullable=False,
            server_default="USER",
        ),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default="true"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.UniqueConstraint("tenant_id", "user_id", name="uq_tenant_memberships_tenant_user"),
    )
    op.create_index("ix_tenant_memberships_tenant_id", "tenant_memberships", ["tenant_id"])
    op.create_index("ix_tenant_memberships_user_id", "tenant_memberships", ["user_id"])
    op.create_index("ix_tenant_memberships_user_active", "tenant_memberships", ["user_id", "is_active"])

    op.create_table(
        "auth_sessions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("tenants.id", ondelete="SET NULL"), nullable=True),
        sa.Column("refresh_token_hash", sa.String(128), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )
    op.create_index("ix_auth_sessions_user_id", "auth_sessions", ["user_id"])
    op.create_index("ix_auth_sessions_tenant_id", "auth_sessions", ["tenant_id"])
    op.create_index("ix_auth_sessions_refresh_token_hash", "auth_sessions", ["refresh_token_hash"])

    op.create_table(
        "audit_logs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("tenants.id", ondelete="SET NULL"), nullable=True),
        sa.Column("actor_user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("action", sa.String(100), nullable=False),
        sa.Column("resource_type", sa.String(100), nullable=False),
        sa.Column("resource_id", sa.String(100), nullable=True),
        sa.Column("metadata", postgresql.JSONB(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )
    op.create_index("ix_audit_logs_tenant_id", "audit_logs", ["tenant_id"])
    op.create_index("ix_audit_logs_actor_user_id", "audit_logs", ["actor_user_id"])
    op.create_index("ix_audit_logs_action", "audit_logs", ["action"])
    op.create_index("ix_audit_logs_created_at", "audit_logs", ["created_at"])

    op.create_table(
        "tenant_whatsapp_sessions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, unique=True),
        sa.Column("session_key", sa.String(120), nullable=False),
        sa.Column("phone_number", sa.String(30), nullable=True),
        sa.Column("status", sa.String(30), nullable=False, server_default="idle"),
        sa.Column("last_connected_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_disconnected_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )
    op.create_index("ix_tenant_whatsapp_sessions_session_key", "tenant_whatsapp_sessions", ["session_key"], unique=True)

    # 2. Extend users & business_settings
    op.add_column("users", sa.Column("is_super_admin", sa.Boolean(), nullable=False, server_default="false"))
    op.add_column(
        "users",
        sa.Column("last_tenant_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("tenants.id", ondelete="SET NULL"), nullable=True),
    )
    op.add_column("business_settings", sa.Column("logo_url", sa.String(512), nullable=True))

    # 3. Add nullable tenant_id to all tenant-owned tables
    for tbl in TENANT_SCOPED_TABLES:
        op.add_column(
            tbl,
            sa.Column("tenant_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=True),
        )

    # 4. Backfill existing single-tenant data into a default tenant
    op.execute(
        """
        DO $$
        DECLARE
            has_existing boolean;
            default_tid uuid;
            biz_name text;
            slug_base text;
        BEGIN
            SELECT (
                EXISTS(SELECT 1 FROM users) OR
                EXISTS(SELECT 1 FROM business_settings) OR
                EXISTS(SELECT 1 FROM products) OR
                EXISTS(SELECT 1 FROM product_units) OR
                EXISTS(SELECT 1 FROM customers) OR
                EXISTS(SELECT 1 FROM orders) OR
                EXISTS(SELECT 1 FROM inventory_transactions) OR
                EXISTS(SELECT 1 FROM whatsapp_messages)
            ) INTO has_existing;

            IF has_existing THEN
                SELECT business_name INTO biz_name FROM business_settings ORDER BY created_at ASC LIMIT 1;
                IF biz_name IS NULL OR btrim(biz_name) = '' THEN
                    biz_name := 'Jalaram Khakhra';
                END IF;

                slug_base := regexp_replace(lower(btrim(biz_name)), '[^a-z0-9]+', '-', 'g');
                slug_base := trim(both '-' from slug_base);
                IF slug_base = '' THEN
                    slug_base := 'default-tenant';
                END IF;

                default_tid := gen_random_uuid();
                INSERT INTO tenants (id, name, slug, is_active, whatsapp_enabled)
                VALUES (default_tid, biz_name, left(slug_base, 100), true, true);

                INSERT INTO tenant_whatsapp_sessions (id, tenant_id, session_key, status)
                VALUES (gen_random_uuid(), default_tid, 'tenant-' || default_tid::text, 'idle');

                UPDATE business_settings SET tenant_id = default_tid WHERE tenant_id IS NULL;
                UPDATE products SET tenant_id = default_tid WHERE tenant_id IS NULL;
                UPDATE product_units SET tenant_id = default_tid WHERE tenant_id IS NULL;
                UPDATE customers SET tenant_id = default_tid WHERE tenant_id IS NULL;
                UPDATE orders SET tenant_id = default_tid WHERE tenant_id IS NULL;
                UPDATE order_items SET tenant_id = default_tid WHERE tenant_id IS NULL;
                UPDATE order_payments SET tenant_id = default_tid WHERE tenant_id IS NULL;
                UPDATE order_deliveries SET tenant_id = default_tid WHERE tenant_id IS NULL;
                UPDATE order_delivery_items SET tenant_id = default_tid WHERE tenant_id IS NULL;
                UPDATE inventory_transactions SET tenant_id = default_tid WHERE tenant_id IS NULL;
                UPDATE whatsapp_messages SET tenant_id = default_tid WHERE tenant_id IS NULL;

                INSERT INTO tenant_memberships (id, tenant_id, user_id, role, is_active, created_at, updated_at)
                SELECT
                    gen_random_uuid(),
                    default_tid,
                    u.id,
                    CASE WHEN u.role::text IN ('ADMIN', 'OWNER') THEN 'ADMIN'::user_role ELSE 'USER'::user_role END,
                    u.is_active,
                    u.created_at,
                    u.updated_at
                FROM users u
                ON CONFLICT (tenant_id, user_id) DO NOTHING;

                UPDATE users SET last_tenant_id = default_tid WHERE last_tenant_id IS NULL;
            END IF;
        END $$;
        """
    )

    # 5. Drop legacy global role from users now that tenant_memberships holds roles
    op.drop_column("users", "role")

    # 6. Enforce NOT NULL on tenant_id for all 11 tenant tables
    for tbl in TENANT_SCOPED_TABLES:
        op.alter_column(tbl, "tenant_id", nullable=False)

    # 7. Replace old global unique constraints/indexes with tenant-scoped constraints
    op.execute("ALTER TABLE products DROP CONSTRAINT IF EXISTS products_product_name_key")
    op.execute("DROP INDEX IF EXISTS products_product_name_key")
    op.create_unique_constraint("uq_products_tenant_name", "products", ["tenant_id", "product_name"])
    op.create_unique_constraint("uq_products_tenant_id", "products", ["tenant_id", "id"])

    op.execute("ALTER TABLE product_units DROP CONSTRAINT IF EXISTS product_units_name_key")
    op.execute("DROP INDEX IF EXISTS product_units_name_key")
    op.create_unique_constraint("uq_product_units_tenant_name", "product_units", ["tenant_id", "name"])

    op.execute("ALTER TABLE customers DROP CONSTRAINT IF EXISTS customers_customer_phone_number_key")
    op.execute("DROP INDEX IF EXISTS ix_customers_customer_phone_number")
    op.create_unique_constraint("uq_customers_tenant_phone", "customers", ["tenant_id", "customer_phone_number"])
    op.create_unique_constraint("uq_customers_tenant_id", "customers", ["tenant_id", "id"])

    op.execute("ALTER TABLE orders DROP CONSTRAINT IF EXISTS orders_order_number_key")
    op.execute("DROP INDEX IF EXISTS ix_orders_order_number")
    op.execute("ALTER TABLE orders DROP CONSTRAINT IF EXISTS orders_invoice_number_key")
    op.execute("DROP INDEX IF EXISTS ix_orders_invoice_number")
    op.create_unique_constraint("uq_orders_tenant_order_number", "orders", ["tenant_id", "order_number"])
    op.create_unique_constraint("uq_orders_tenant_invoice_number", "orders", ["tenant_id", "invoice_number"])
    op.create_unique_constraint("uq_orders_tenant_id", "orders", ["tenant_id", "id"])

    op.create_unique_constraint("uq_business_settings_tenant", "business_settings", ["tenant_id"])
    op.create_unique_constraint("uq_order_items_tenant_id", "order_items", ["tenant_id", "id"])
    op.create_unique_constraint("uq_order_deliveries_tenant_id", "order_deliveries", ["tenant_id", "id"])

    # 8. Replace single-column FKs with composite (tenant_id, fk) FKs to block cross-tenant references in Postgres
    fk_drops = [
        ("orders", "orders_customer_id_fkey"),
        ("order_items", "order_items_order_id_fkey"),
        ("order_items", "order_items_product_id_fkey"),
        ("order_payments", "order_payments_order_id_fkey"),
        ("order_deliveries", "order_deliveries_order_id_fkey"),
        ("order_delivery_items", "order_delivery_items_delivery_id_fkey"),
        ("order_delivery_items", "order_delivery_items_order_item_id_fkey"),
        ("order_delivery_items", "order_delivery_items_product_id_fkey"),
        ("inventory_transactions", "inventory_transactions_product_id_fkey"),
        ("whatsapp_messages", "whatsapp_messages_order_id_fkey"),
    ]
    for tbl, con in fk_drops:
        op.execute(f'ALTER TABLE "{tbl}" DROP CONSTRAINT IF EXISTS "{con}"')

    op.create_foreign_key(
        "fk_orders_tenant_customer",
        "orders",
        "customers",
        ["tenant_id", "customer_id"],
        ["tenant_id", "id"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        "fk_order_items_tenant_order",
        "order_items",
        "orders",
        ["tenant_id", "order_id"],
        ["tenant_id", "id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        "fk_order_items_tenant_product",
        "order_items",
        "products",
        ["tenant_id", "product_id"],
        ["tenant_id", "id"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        "fk_order_payments_tenant_order",
        "order_payments",
        "orders",
        ["tenant_id", "order_id"],
        ["tenant_id", "id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        "fk_order_deliveries_tenant_order",
        "order_deliveries",
        "orders",
        ["tenant_id", "order_id"],
        ["tenant_id", "id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        "fk_delivery_items_tenant_delivery",
        "order_delivery_items",
        "order_deliveries",
        ["tenant_id", "delivery_id"],
        ["tenant_id", "id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        "fk_delivery_items_tenant_order_item",
        "order_delivery_items",
        "order_items",
        ["tenant_id", "order_item_id"],
        ["tenant_id", "id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        "fk_delivery_items_tenant_product",
        "order_delivery_items",
        "products",
        ["tenant_id", "product_id"],
        ["tenant_id", "id"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        "fk_inventory_tx_tenant_product",
        "inventory_transactions",
        "products",
        ["tenant_id", "product_id"],
        ["tenant_id", "id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        "fk_whatsapp_messages_tenant_order",
        "whatsapp_messages",
        "orders",
        ["tenant_id", "order_id"],
        ["tenant_id", "id"],
        ondelete="CASCADE",
    )

    # 9. Add tenant-scoped query indexes
    op.create_index("ix_products_tenant_id", "products", ["tenant_id"])
    op.create_index("ix_products_tenant_active", "products", ["tenant_id", "is_active"])
    op.create_index("ix_product_units_tenant_id", "product_units", ["tenant_id"])
    op.create_index("ix_customers_tenant_id", "customers", ["tenant_id"])
    op.create_index("ix_customers_tenant_active", "customers", ["tenant_id", "is_active"])
    op.create_index("ix_orders_tenant_id", "orders", ["tenant_id"])
    op.create_index("ix_orders_tenant_created_at", "orders", ["tenant_id", "created_at"])
    op.create_index("ix_orders_tenant_status", "orders", ["tenant_id", "order_status"])
    op.create_index("ix_orders_tenant_customer_id", "orders", ["tenant_id", "customer_id"])
    op.create_index("ix_order_items_tenant_id", "order_items", ["tenant_id"])
    op.create_index("ix_order_items_tenant_order_id", "order_items", ["tenant_id", "order_id"])
    op.create_index("ix_order_items_tenant_product_id", "order_items", ["tenant_id", "product_id"])
    op.create_index("ix_order_payments_tenant_id", "order_payments", ["tenant_id"])
    op.create_index("ix_order_payments_tenant_order_id", "order_payments", ["tenant_id", "order_id"])
    op.create_index("ix_order_deliveries_tenant_id", "order_deliveries", ["tenant_id"])
    op.create_index("ix_order_deliveries_tenant_order_id", "order_deliveries", ["tenant_id", "order_id"])
    op.create_index("ix_order_delivery_items_tenant_id", "order_delivery_items", ["tenant_id"])
    op.create_index("ix_inventory_transactions_tenant_id", "inventory_transactions", ["tenant_id"])
    op.create_index("ix_inventory_tx_tenant_product_id", "inventory_transactions", ["tenant_id", "product_id"])
    op.create_index("ix_inventory_tx_tenant_created_at", "inventory_transactions", ["tenant_id", "created_at"])
    op.create_index("ix_whatsapp_messages_tenant_id", "whatsapp_messages", ["tenant_id"])
    op.create_index("ix_whatsapp_messages_tenant_order_id", "whatsapp_messages", ["tenant_id", "order_id"])
    op.create_index("ix_whatsapp_messages_tenant_created_at", "whatsapp_messages", ["tenant_id", "created_at"])

    # 10. Restricted runtime role (NOBYPASSRLS, non-owner) + strict PostgreSQL Row-Level Security
    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'oms_runtime') THEN
                CREATE ROLE oms_runtime NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
            END IF;
            EXECUTE format('GRANT %I TO %I', 'oms_runtime', current_user);
        EXCEPTION WHEN insufficient_privilege THEN
            RAISE NOTICE 'Skipping oms_runtime creation due to insufficient privilege';
        END $$;
        """
    )

    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'oms_runtime') THEN
                GRANT USAGE ON SCHEMA public TO oms_runtime;
                GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO oms_runtime;
                GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO oms_runtime;
            END IF;
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
                REVOKE ALL ON ALL TABLES IN SCHEMA public FROM anon;
            END IF;
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
                REVOKE ALL ON ALL TABLES IN SCHEMA public FROM authenticated;
            END IF;
        END $$;
        """
    )

    for tbl in TENANT_SCOPED_TABLES:
        op.execute(f'ALTER TABLE public."{tbl}" ENABLE ROW LEVEL SECURITY')
        op.execute(f'ALTER TABLE public."{tbl}" FORCE ROW LEVEL SECURITY')
        op.execute(f'DROP POLICY IF EXISTS tenant_isolation_policy ON public."{tbl}"')
        op.execute(
            f"""
            CREATE POLICY tenant_isolation_policy ON public."{tbl}"
            AS PERMISSIVE FOR ALL
            USING (tenant_id = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid)
            WITH CHECK (tenant_id = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid)
            """
        )

    for tbl in PLATFORM_TABLES:
        op.execute(f'ALTER TABLE public."{tbl}" ENABLE ROW LEVEL SECURITY')
        op.execute(f'DROP POLICY IF EXISTS platform_runtime_policy ON public."{tbl}"')
        op.execute(
            """
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'oms_runtime') THEN
                    EXECUTE 'CREATE POLICY platform_runtime_policy ON public."%s" FOR ALL TO oms_runtime USING (true) WITH CHECK (true)';
                END IF;
            END $$;
            """
            % tbl
        )


def downgrade() -> None:
    # Reverse policies & indexes in safe order; keeps RLS enabled where legacy migration had it.
    for tbl in TENANT_SCOPED_TABLES:
        op.execute(f'DROP POLICY IF EXISTS tenant_isolation_policy ON public."{tbl}"')
        op.execute(f'ALTER TABLE public."{tbl}" NO FORCE ROW LEVEL SECURITY')
    for tbl in PLATFORM_TABLES:
        op.execute(f'DROP POLICY IF EXISTS platform_runtime_policy ON public."{tbl}"')

    op.add_column(
        "users",
        sa.Column(
            "role",
            postgresql.ENUM("OWNER", "ADMIN", "USER", name="user_role", create_type=False),
            nullable=False,
            server_default="USER",
        ),
    )
    op.execute(
        """
        UPDATE users u
        SET role = COALESCE(
            (SELECT tm.role FROM tenant_memberships tm WHERE tm.user_id = u.id ORDER BY tm.created_at ASC LIMIT 1),
            'USER'::user_role
        )
        """
    )

    for tbl in TENANT_SCOPED_TABLES:
        op.drop_column(tbl, "tenant_id")

    op.drop_column("business_settings", "logo_url")
    op.drop_column("users", "last_tenant_id")
    op.drop_column("users", "is_super_admin")

    op.drop_table("tenant_whatsapp_sessions")
    op.drop_table("audit_logs")
    op.drop_table("auth_sessions")
    op.drop_table("tenant_memberships")
    op.drop_table("tenants")
