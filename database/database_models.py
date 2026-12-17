import enum
import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Enum,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import declarative_base

Base = declarative_base()


class TimeStamp:
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )


class UserRole(enum.Enum):
    ADMIN = "admin"
    USER = "user"


class Tenants(TimeStamp, Base):
    """Master table of independent businesses (tenants)."""
    __tablename__ = "tenants"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name = Column(String(255), nullable=False)
    slug = Column(String(100), unique=True, index=True, nullable=False)
    logo_url = Column(String(512), nullable=True)
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")
    whatsapp_enabled = Column(Boolean, nullable=False, default=False, server_default="false")


class Users(TimeStamp, Base):
    """Global user accounts; tenant membership & roles live in tenant_memberships."""
    __tablename__ = "users"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name = Column(String(100), nullable=False)
    email = Column(String(255), unique=True, index=True, nullable=True)
    phone_number = Column(String(20), unique=True, index=True, nullable=False)
    password = Column(String(512), nullable=False)
    profile_picture = Column(String(512), nullable=True)
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")
    is_super_admin = Column(Boolean, nullable=False, default=False, server_default="false")
    last_tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="SET NULL"), nullable=True)

    __table_args__ = (
        Index(
            "uq_users_single_super_admin",
            "is_super_admin",
            unique=True,
            postgresql_where=text("is_super_admin IS TRUE"),
        ),
    )


class TenantMemberships(TimeStamp, Base):
    """Many-to-many link between global users and tenants, with per-tenant role."""
    __tablename__ = "tenant_memberships"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    role = Column(Enum(UserRole, name="user_role", create_type=False), nullable=False, default=UserRole.USER)
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")

    __table_args__ = (
        UniqueConstraint("tenant_id", "user_id", name="uq_tenant_memberships_tenant_user"),
        Index("ix_tenant_memberships_user_active", "user_id", "is_active"),
    )


class AuthSessions(TimeStamp, Base):
    """Persistent authentication sessions supporting refresh-token rotation and revocation."""
    __tablename__ = "auth_sessions"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="SET NULL"), nullable=True, index=True)
    refresh_token_hash = Column(String(128), nullable=False, index=True)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    revoked_at = Column(DateTime(timezone=True), nullable=True)
    last_used_at = Column(DateTime(timezone=True), nullable=True)


class AuditLogs(Base):
    """Security and administrative audit trail."""
    __tablename__ = "audit_logs"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="SET NULL"), nullable=True, index=True)
    actor_user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    action = Column(String(100), nullable=False, index=True)
    resource_type = Column(String(100), nullable=False)
    resource_id = Column(String(100), nullable=True)
    details = Column("metadata", JSONB, nullable=True)
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        index=True,
    )


class TenantWhatsAppSessions(TimeStamp, Base):
    """Independent WhatsApp gateway session metadata per tenant."""
    __tablename__ = "tenant_whatsapp_sessions"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, unique=True)
    session_key = Column(String(120), nullable=False, unique=True, index=True)
    phone_number = Column(String(30), nullable=True)
    status = Column(String(30), nullable=False, default="idle", server_default="idle")
    last_connected_at = Column(DateTime(timezone=True), nullable=True)
    last_disconnected_at = Column(DateTime(timezone=True), nullable=True)
    last_error = Column(Text, nullable=True)


class BusinessSettings(TimeStamp, Base):
    """Business settings table (one row per tenant)."""
    __tablename__ = "business_settings"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, unique=True)
    business_name = Column(String(255), nullable=False)
    business_address = Column(Text, nullable=False)
    business_phone_number = Column(String(20), nullable=False)
    business_email = Column(String(255), nullable=True)
    gst_number = Column(String(20), nullable=True)
    upi_id = Column(String(50), nullable=False)
    upi_qr_image = Column(String(512), nullable=False)
    logo_url = Column(String(512), nullable=True)
    tax_rate = Column(Numeric(5, 2), nullable=False, default=18.00)
    shipping_rate = Column(Numeric(5, 2), nullable=False, default=15.00)


class Products(TimeStamp, Base):
    """Products table (tenant-scoped)."""
    __tablename__ = "products"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True)
    product_name = Column(String(255), nullable=False)
    price_per_kg = Column(Numeric(10, 2), nullable=False)
    cost_price_per_kg = Column(Numeric(10, 2), nullable=True)
    product_image = Column(String(512), nullable=True)
    min_stock_kg = Column(Numeric(10, 2), nullable=False, default=0)
    is_active = Column(Boolean, nullable=False, default=True)
    unit = Column(String(30), nullable=False, default="kg", server_default="kg")

    __table_args__ = (
        UniqueConstraint("tenant_id", "product_name", name="uq_products_tenant_name"),
        UniqueConstraint("tenant_id", "id", name="uq_products_tenant_id"),
        Index("ix_products_tenant_active", "tenant_id", "is_active"),
    )


class ProductUnits(TimeStamp, Base):
    """Units offered in the product form per tenant."""
    __tablename__ = "product_units"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True)
    name = Column(String(30), nullable=False)

    __table_args__ = (
        UniqueConstraint("tenant_id", "name", name="uq_product_units_tenant_name"),
    )


class Customers(TimeStamp, Base):
    """Customers table (tenant-scoped)."""
    __tablename__ = "customers"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True)
    customer_name = Column(String(255), nullable=False)
    customer_phone_number = Column(String(20), nullable=False)
    customer_address = Column(String(512), nullable=True)
    customer_city = Column(String(100), nullable=True)
    is_active = Column(Boolean, nullable=False, default=True)

    __table_args__ = (
        UniqueConstraint("tenant_id", "customer_phone_number", name="uq_customers_tenant_phone"),
        UniqueConstraint("tenant_id", "id", name="uq_customers_tenant_id"),
        Index("ix_customers_tenant_active", "tenant_id", "is_active"),
    )


class OrderStatus(enum.Enum):
    PENDING = "pending"
    PARTIAL = "partial"
    FULFILLED = "fulfilled"
    CANCELLED = "cancelled"


class PaymentStatus(enum.Enum):
    UNPAID = "unpaid"
    PAID = "paid"
    PARTIAL = "partial"


class Orders(TimeStamp, Base):
    """Orders table (tenant-scoped with composite FK to customers)."""
    __tablename__ = "orders"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True)
    order_number = Column(String(50), nullable=False)
    invoice_number = Column(String(50), nullable=True)
    customer_id = Column(UUID(as_uuid=True), nullable=False)
    customer_name = Column(String(255), nullable=False)
    customer_phone_number = Column(String(20), nullable=False)
    order_status = Column(Enum(OrderStatus, name="order_status"), nullable=False, default=OrderStatus.PENDING)
    payment_status = Column(Enum(PaymentStatus, name="payment_status"), nullable=False, default=PaymentStatus.UNPAID)
    subtotal = Column(Numeric(12, 2), nullable=False)
    total = Column(Numeric(12, 2), nullable=False)
    amount_paid = Column(Numeric(12, 2), nullable=False, default=0, server_default="0")
    notes = Column(Text, nullable=True)
    invoiced_at = Column(DateTime(timezone=True), nullable=True)
    invoice_snapshot = Column(JSONB, nullable=True)

    __table_args__ = (
        UniqueConstraint("tenant_id", "order_number", name="uq_orders_tenant_order_number"),
        UniqueConstraint("tenant_id", "invoice_number", name="uq_orders_tenant_invoice_number"),
        UniqueConstraint("tenant_id", "id", name="uq_orders_tenant_id"),
        ForeignKeyConstraint(
            ["tenant_id", "customer_id"],
            ["customers.tenant_id", "customers.id"],
            ondelete="RESTRICT",
            name="fk_orders_tenant_customer",
        ),
        Index("ix_orders_tenant_created_at", "tenant_id", "created_at"),
        Index("ix_orders_tenant_status", "tenant_id", "order_status"),
        Index("ix_orders_tenant_customer_id", "tenant_id", "customer_id"),
    )


class OrderPayments(TimeStamp, Base):
    """Money received against an order (tenant-scoped)."""
    __tablename__ = "order_payments"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True)
    order_id = Column(UUID(as_uuid=True), nullable=False)
    amount = Column(Numeric(12, 2), nullable=False)
    note = Column(Text, nullable=True)
    received_by = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "order_id"],
            ["orders.tenant_id", "orders.id"],
            ondelete="CASCADE",
            name="fk_order_payments_tenant_order",
        ),
        Index("ix_order_payments_tenant_order_id", "tenant_id", "order_id"),
    )


class WhatsAppMessages(TimeStamp, Base):
    """WhatsApp messages sent by a tenant."""
    __tablename__ = "whatsapp_messages"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True)
    order_id = Column(UUID(as_uuid=True), nullable=True)
    phone = Column(String(20), nullable=False)
    kind = Column(String(20), nullable=False, default="bill")
    status = Column(String(20), nullable=False, default="sending")
    wa_message_id = Column(String(64), nullable=True, index=True)
    error = Column(Text, nullable=True)
    sent_by = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    sent_by_name = Column(String(100), nullable=True)

    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "order_id"],
            ["orders.tenant_id", "orders.id"],
            ondelete="CASCADE",
            name="fk_whatsapp_messages_tenant_order",
        ),
        Index("ix_whatsapp_messages_tenant_order_id", "tenant_id", "order_id"),
        Index("ix_whatsapp_messages_tenant_created_at", "tenant_id", "created_at"),
    )


class OrderItems(TimeStamp, Base):
    """Order items table (tenant-scoped)."""
    __tablename__ = "order_items"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True)
    order_id = Column(UUID(as_uuid=True), nullable=False)
    product_id = Column(UUID(as_uuid=True), nullable=False)
    quantity_kg = Column(Numeric(10, 2), nullable=False)
    delivered_kg = Column(Numeric(10, 2), nullable=False, default=0, server_default="0")
    price_per_kg = Column(Numeric(10, 2), nullable=False)
    cost_price_per_kg = Column(Numeric(10, 2), nullable=True)
    line_total = Column(Numeric(12, 2), nullable=False)
    profit = Column(Numeric(12, 2), nullable=True)
    unit = Column(String(30), nullable=False, default="kg", server_default="kg")

    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_order_items_tenant_id"),
        ForeignKeyConstraint(
            ["tenant_id", "order_id"],
            ["orders.tenant_id", "orders.id"],
            ondelete="CASCADE",
            name="fk_order_items_tenant_order",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "product_id"],
            ["products.tenant_id", "products.id"],
            ondelete="RESTRICT",
            name="fk_order_items_tenant_product",
        ),
        Index("ix_order_items_tenant_order_id", "tenant_id", "order_id"),
        Index("ix_order_items_tenant_product_id", "tenant_id", "product_id"),
    )


class OrderDeliveries(TimeStamp, Base):
    """One dispatch/delivery event for an order (tenant-scoped)."""
    __tablename__ = "order_deliveries"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True)
    order_id = Column(UUID(as_uuid=True), nullable=False)
    note = Column(Text, nullable=True)
    delivered_by = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_order_deliveries_tenant_id"),
        ForeignKeyConstraint(
            ["tenant_id", "order_id"],
            ["orders.tenant_id", "orders.id"],
            ondelete="CASCADE",
            name="fk_order_deliveries_tenant_order",
        ),
        Index("ix_order_deliveries_tenant_order_id", "tenant_id", "order_id"),
    )


class OrderDeliveryItems(TimeStamp, Base):
    """Line items included in a single delivery dispatch (tenant-scoped)."""
    __tablename__ = "order_delivery_items"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True)
    delivery_id = Column(UUID(as_uuid=True), nullable=False, index=True)
    order_item_id = Column(UUID(as_uuid=True), nullable=False, index=True)
    product_id = Column(UUID(as_uuid=True), nullable=False)
    quantity_kg = Column(Numeric(10, 2), nullable=False)

    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "delivery_id"],
            ["order_deliveries.tenant_id", "order_deliveries.id"],
            ondelete="CASCADE",
            name="fk_delivery_items_tenant_delivery",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "order_item_id"],
            ["order_items.tenant_id", "order_items.id"],
            ondelete="CASCADE",
            name="fk_delivery_items_tenant_order_item",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "product_id"],
            ["products.tenant_id", "products.id"],
            ondelete="RESTRICT",
            name="fk_delivery_items_tenant_product",
        ),
    )


class InventoryActions(enum.Enum):
    ADD = "add"
    DEDUCT = "deduct"
    ADJUST = "adjust"


class InventoryTransactions(TimeStamp, Base):
    """Inventory transactions table (tenant-scoped)."""
    __tablename__ = "inventory_transactions"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True)
    product_id = Column(UUID(as_uuid=True), nullable=False)
    action = Column(Enum(InventoryActions, name="inventory_actions"), nullable=False)
    quantity_kg = Column(Numeric(10, 2), nullable=False)
    notes = Column(Text, nullable=True)

    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "product_id"],
            ["products.tenant_id", "products.id"],
            ondelete="CASCADE",
            name="fk_inventory_tx_tenant_product",
        ),
        Index("ix_inventory_tx_tenant_product_id", "tenant_id", "product_id"),
        Index("ix_inventory_tx_tenant_created_at", "tenant_id", "created_at"),
    )
