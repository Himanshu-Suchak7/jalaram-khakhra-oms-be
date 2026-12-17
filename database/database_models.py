import enum
import uuid
from datetime import datetime, timezone

from sqlalchemy import Column, String, Boolean, Enum, DateTime, Text, Numeric, ForeignKey
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import declarative_base

Base = declarative_base()


class TimeStamp:
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc)
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc)
    )


class UserRole(enum.Enum):
    ADMIN = 'admin'
    USER = 'user'


class Users(TimeStamp, Base):
    """Users table"""
    __tablename__ = "users"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name = Column(String(100), nullable=False)
    email = Column(String(255), unique=True, index=True, nullable=True)
    phone_number = Column(String(20), unique=True, index=True, nullable=False)
    password = Column(String(512), nullable=False)
    profile_picture = Column(String(512), nullable=True)
    role = Column(Enum(UserRole, name='user_role'), nullable=False, default=UserRole.USER)
    is_active = Column(Boolean, nullable=False, default=True)


class BusinessSettings(TimeStamp, Base):
    """Business settings table"""
    __tablename__ = "business_settings"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    business_name = Column(String(255), nullable=False)
    business_address = Column(Text, nullable=False)
    business_phone_number = Column(String(20), nullable=False)
    business_email = Column(String(255), nullable=True)
    gst_number = Column(String(20), nullable=True)
    upi_id = Column(String(50), nullable=False)
    upi_qr_image = Column(String(512), nullable=False)
    tax_rate = Column(Numeric(5, 2), nullable=False, default=18.00)
    shipping_rate = Column(Numeric(5, 2), nullable=False, default=15.00)


class Products(TimeStamp, Base):
    """Products table"""
    __tablename__ = "products"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    product_name = Column(String(255), nullable=False, unique=True)
    # Selling price (current). OrderItems snapshots the actual sale price.
    price_per_kg = Column(Numeric(10, 2), nullable=False)
    # Cost price (current). OrderItems snapshots the cost used for profit.
    cost_price_per_kg = Column(Numeric(10, 2), nullable=True)
    product_image = Column(String(512), nullable=True)
    min_stock_kg = Column(Numeric(10, 2), nullable=False, default=0)
    is_active = Column(Boolean, nullable=False, default=True)
    # Selling unit ("kg", "piece", "packet", ...). The *_kg columns hold amounts in this unit.
    unit = Column(String(30), nullable=False, default="kg", server_default="kg")


class ProductUnits(TimeStamp, Base):
    """Units offered in the product form; new ones are added from the form."""
    __tablename__ = "product_units"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name = Column(String(30), nullable=False, unique=True)


class OrderStatus(enum.Enum):
    PENDING = 'pending'
    PARTIAL = 'partial'
    FULFILLED = 'fulfilled'
    CANCELLED = 'cancelled'


class PaymentStatus(enum.Enum):
    UNPAID = 'unpaid'
    PAID = 'paid'
    PARTIAL = 'partial'


class Orders(TimeStamp, Base):
    """Orders table"""
    __tablename__ = "orders"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    order_number = Column(String(50), unique=True, index=True, nullable=False)
    invoice_number = Column(String(50), unique=True, index=True, nullable=True)
    customer_id = Column(UUID(as_uuid=True), ForeignKey("customers.id", ondelete="RESTRICT"), nullable=False)
    customer_name = Column(String(255), nullable=False)
    customer_phone_number = Column(String(20), nullable=False)
    order_status = Column(Enum(OrderStatus, name="order_status"), nullable=False, default=OrderStatus.PENDING)
    payment_status = Column(Enum(PaymentStatus, name='payment_status'), nullable=False, default=PaymentStatus.UNPAID)
    subtotal = Column(Numeric(12, 2), nullable=False)
    total = Column(Numeric(12, 2), nullable=False)
    # Sum of OrderPayments.amount, kept in sync on every payment change (fast list/khata queries).
    amount_paid = Column(Numeric(12, 2), nullable=False, default=0, server_default="0")
    notes = Column(Text, nullable=True)
    # Bill issued at delivery: when, and a frozen copy of everything printed on it
    # (items, business, customer address, rates, totals). Old bills never change by themselves.
    invoiced_at = Column(DateTime(timezone=True), nullable=True)
    invoice_snapshot = Column(JSONB, nullable=True)


class OrderPayments(TimeStamp, Base):
    """Money received against an order. One row per payment (cash/UPI on a given day)."""
    __tablename__ = "order_payments"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    order_id = Column(UUID(as_uuid=True), ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, index=True)
    amount = Column(Numeric(12, 2), nullable=False)
    note = Column(Text, nullable=True)
    received_by = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)


class WhatsAppMessages(TimeStamp, Base):
    """Every bill sent from the shop's WhatsApp: who sent it, to whom, and the delivery ticks."""
    __tablename__ = "whatsapp_messages"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    order_id = Column(UUID(as_uuid=True), ForeignKey("orders.id", ondelete="CASCADE"), nullable=True, index=True)
    phone = Column(String(20), nullable=False)
    kind = Column(String(20), nullable=False, default="bill")
    # sending | sent | delivered | read | failed
    status = Column(String(20), nullable=False, default="sending")
    wa_message_id = Column(String(64), nullable=True, index=True)
    error = Column(Text, nullable=True)
    sent_by = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    sent_by_name = Column(String(100), nullable=True)


class OrderItems(TimeStamp, Base):
    """Order items table"""
    __tablename__ = "order_items"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    order_id = Column(UUID(as_uuid=True), ForeignKey("orders.id", ondelete="CASCADE"), nullable=False)
    product_id = Column(UUID(as_uuid=True), ForeignKey("products.id", ondelete="RESTRICT"), nullable=False)
    quantity_kg = Column(Numeric(10, 2), nullable=False)
    delivered_kg = Column(Numeric(10, 2), nullable=False, default=0, server_default="0")
    price_per_kg = Column(Numeric(10, 2), nullable=False)
    # Snapshotted cost price at time of order creation/update (full edit only).
    cost_price_per_kg = Column(Numeric(10, 2), nullable=True)
    line_total = Column(Numeric(12, 2), nullable=False)
    # Precomputed profit for this item line: (price - cost) * quantity
    profit = Column(Numeric(12, 2), nullable=True)
    # Unit of the product when it was ordered (kept so old orders/bills stay correct).
    unit = Column(String(30), nullable=False, default="kg", server_default="kg")


class OrderDeliveries(TimeStamp, Base):
    """One dispatch/delivery event for an order (supports partial deliveries)."""
    __tablename__ = "order_deliveries"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    order_id = Column(UUID(as_uuid=True), ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, index=True)
    note = Column(Text, nullable=True)
    delivered_by = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)


class OrderDeliveryItems(TimeStamp, Base):
    """Line items included in a single delivery dispatch."""
    __tablename__ = "order_delivery_items"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    delivery_id = Column(UUID(as_uuid=True), ForeignKey("order_deliveries.id", ondelete="CASCADE"), nullable=False, index=True)
    order_item_id = Column(UUID(as_uuid=True), ForeignKey("order_items.id", ondelete="CASCADE"), nullable=False, index=True)
    product_id = Column(UUID(as_uuid=True), ForeignKey("products.id", ondelete="RESTRICT"), nullable=False)
    quantity_kg = Column(Numeric(10, 2), nullable=False)


class InventoryActions(enum.Enum):
    ADD = 'add'
    DEDUCT = 'deduct'
    ADJUST = 'adjust'


class InventoryTransactions(TimeStamp, Base):
    """Inventory transactions table"""
    __tablename__ = "inventory_transactions"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    product_id = Column(UUID(as_uuid=True), ForeignKey("products.id", ondelete="CASCADE"), nullable=False)
    action = Column(Enum(InventoryActions, name='inventory_actions'), nullable=False)
    quantity_kg = Column(Numeric(10, 2), nullable=False)
    notes = Column(Text, nullable=True)


class Customers(TimeStamp, Base):
    """Customers table"""
    __tablename__ = "customers"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    customer_name = Column(String(255), nullable=False)
    customer_phone_number = Column(String(20), nullable=False, index=True, unique=True)
    customer_address = Column(String(512), nullable=True)
    customer_city = Column(String(100), nullable=True)
    is_active = Column(Boolean, nullable=False, default=True)
