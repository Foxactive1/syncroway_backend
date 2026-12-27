"""
SyncroWay — modelos de domínio.
Suporta produtos (e-commerce) e serviços (vertical nativa transacional).

Pronto para piloto: todas as FKs de tabelas financeiras têm semântica
explícita (RESTRICT ou SET NULL), todos os `state`/`type`/`status` que
controlam fluxo têm CHECK, e o ledger de estoque/transações é preservado
em hard-delete (passive_deletes=True).
"""
"""Modelos novos para a cobrança Asaas — mesclar em app/models.py.

Também adicionar em User:
    asaas_customer_id = db.Column(db.String(64), unique=True, index=True)
"""
import secrets
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP

from werkzeug.security import check_password_hash

from ..extensions import db
from ..utils import utcnow


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def generate_order_code():
    """Código público do pedido, único e não sequencial.

    Chamado na criação; `Order.code` é NOT NULL e único. Colisão
    (improvável: 16^12) gera IntegrityError no INSERT — camada de serviço
    regera.
    """
    return f"SW-{secrets.token_hex(6).upper()}"


# ═══════════════════════════════════════════════════════════════
# MIXINS
# ═══════════════════════════════════════════════════════════════

class TimestampMixin:
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    updated_at = db.Column(
        db.DateTime,
        default=utcnow,
        onupdate=utcnow,
        nullable=False,
    )


class SoftDeleteMixin:
    deleted_at = db.Column(db.DateTime, nullable=True)

    @property
    def is_deleted(self) -> bool:
        return self.deleted_at is not None

    def soft_delete(self):
        self.deleted_at = utcnow()

    def restore(self):
        self.deleted_at = None


# ═══════════════════════════════════════════════════════════════
# CONSTANTES
# ═══════════════════════════════════════════════════════════════

class UserRole:
    ADMIN    = "admin"
    MERCHANT = "merchant"
    STORE    = MERCHANT        # alias retrocompatível
    DRIVER   = "driver"
    CUSTOMER = "customer"
    PROVIDER = "provider"
    ALL = {ADMIN, MERCHANT, DRIVER, CUSTOMER, PROVIDER}


class CategoryKind:
    PRODUCT = "product"
    SERVICE = "service"
    BOTH    = "both"


class OrderType:
    PRODUCT = "product"
    SERVICE = "service"


class OrderStatus:
    PENDING          = "pending"
    CONFIRMED        = "confirmed"
    CANCELLED        = "cancelled"
    PREPARING        = "preparing"
    READY            = "ready"
    PICKED_UP        = "picked_up"
    OUT_FOR_DELIVERY = "out_for_delivery"
    DELIVERED        = "delivered"
    SCHEDULED        = "scheduled"
    IN_PROGRESS      = "in_progress"
    COMPLETED        = "completed"
    UNDER_REVIEW     = "under_review"


class PaymentStatus:
    PENDING  = "pending"
    PAID     = "paid"
    HELD     = "held"
    REFUNDED = "refunded"
    FAILED   = "failed"
    # Estorno parcial mantém PAID (saldo em orders.refunded_amount) para
    # não travar entrega/liquidação do restante; chargeback é terminal.
    CHARGEBACK = "chargeback"


class PaymentMethod:
    CASH        = "cash"
    PIX         = "pix"
    CARD_ONLINE = "card_online"

    ALL = {CASH, PIX, CARD_ONLINE}
    GATEWAY = {PIX, CARD_ONLINE}


class ServicePricingModel:
    FIXED    = "fixed"
    HOURLY   = "hourly"
    ON_QUOTE = "on_quote"
    ALL = {FIXED, HOURLY, ON_QUOTE}


class ServiceModality:
    IN_PERSON = "in_person"
    REMOTE    = "remote"
    AT_SHOP   = "at_shop"


class VerificationStatus:
    UNVERIFIED = "unverified"
    PENDING    = "pending"
    VERIFIED   = "verified"
    PREMIUM    = "premium"
    SUSPENDED  = "suspended"


class QuoteStatus:
    DRAFT     = "draft"
    SENT      = "sent"
    ACCEPTED  = "accepted"
    REJECTED  = "rejected"
    EXPIRED   = "expired"
    WITHDRAWN = "withdrawn"


class ServiceRequestStatus:
    OPEN      = "open"
    MATCHED   = "matched"
    CONVERTED = "converted"
    CANCELLED = "cancelled"
    EXPIRED   = "expired"


class ScheduleSlotStatus:
    FREE      = "free"
    RESERVED  = "reserved"
    BLOCKED   = "blocked"


class AppointmentStatus:
    PENDING   = "pending"
    CONFIRMED = "confirmed"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class DeliveryStatus:
    AWAITING_DRIVER = "awaiting_driver"
    ASSIGNED        = "assigned"
    ACCEPTED        = "accepted"
    PICKED_UP       = "picked_up"
    DELIVERED       = "delivered"
    CANCELLED       = "cancelled"


class TransactionType:
    COMMISSION        = "commission"
    STORE_RECEIVABLE  = "store_receivable"
    DELIVERY_FEE      = "delivery_fee"
    PROVIDER_RECEIVABLE = "provider_receivable"
    REFUND            = "refund"


class TransactionStatus:
    PENDING  = "pending"
    SETTLED  = "settled"
    REFUNDED = "refunded"
    FAILED   = "failed"


class StockMovementType:
    """Tipos formais de movimento de estoque.

    `initial` e `sale` são controlados pelo sistema (cadastro / checkout).
    Os demais são lançados manualmente pelo lojista via API.
    """
    INITIAL       = "initial"
    PURCHASE      = "purchase"
    SALE          = "sale"
    RETURN_IN     = "return_in"
    RETURN_OUT    = "return_out"
    LOSS          = "loss"
    INTERNAL_USE  = "internal_use"
    ADJUSTMENT    = "adjustment"

    MANUAL_TYPES = {PURCHASE, RETURN_IN, RETURN_OUT, LOSS, INTERNAL_USE}

    DIRECTIONS = {
        INITIAL:      +1,
        PURCHASE:     +1,
        SALE:         -1,
        RETURN_IN:    +1,
        RETURN_OUT:   -1,
        LOSS:         -1,
        INTERNAL_USE: -1,
    }

    REQUIRE_REASON = {LOSS, INTERNAL_USE, RETURN_OUT, RETURN_IN}

    ALL = set(DIRECTIONS) | {ADJUSTMENT}


# ═══════════════════════════════════════════════════════════════
# USERS
# ═══════════════════════════════════════════════════════════════

class User(TimestampMixin, SoftDeleteMixin, db.Model):
    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(180), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    phone = db.Column(db.String(30))
    # `document` (CPF/CNPJ) + SoftDeleteMixin: índice único fica preso ao
    # registro soft-deletado. Intencional (evita recadastro após banimento).
    document = db.Column(db.String(20), unique=True)
    role = db.Column(db.String(30), default=UserRole.CUSTOMER,
                     nullable=False, index=True)
    active = db.Column(db.Boolean, default=True, nullable=False)
    email_verified_at = db.Column(db.DateTime)
    last_login_at = db.Column(db.DateTime)

    # ─── Relacionamentos ───────────────────────────────
    # cascade="all, delete-orphan" só em filhos "owned" (1:1 ou cart).
    # passive_deletes=True em histórico/auditoria: DB recusa hard-delete,
    # ORM não tenta nulificar FK.
    stores = db.relationship(
        "Store", back_populates="owner", lazy=True, passive_deletes=True,
    )
    orders = db.relationship(
        "Order", back_populates="customer",
        foreign_keys="Order.customer_id", lazy=True, passive_deletes=True,
    )
    cart = db.relationship("Cart", back_populates="customer",
                           uselist=False, cascade="all, delete-orphan")
    appointments = db.relationship(
        "Appointment", back_populates="customer",
        foreign_keys="Appointment.customer_id", lazy=True, passive_deletes=True,
    )
    refresh_tokens = db.relationship(
        "RefreshToken", back_populates="user",
        cascade="all, delete-orphan", lazy=True,
    )
    driver_profile = db.relationship(
        "DriverProfile", back_populates="user",
        uselist=False, cascade="all, delete-orphan",
    )
    deliveries = db.relationship(
        "Delivery", back_populates="driver", lazy=True, passive_deletes=True,
        foreign_keys="Delivery.driver_id",
    )

    provider_profile = db.relationship(
        "ServiceProviderProfile", back_populates="user",
        uselist=False, cascade="all, delete-orphan",
    )
    services_offered = db.relationship(
        "Service", back_populates="provider",
        foreign_keys="Service.provider_id", lazy=True, passive_deletes=True,
    )
    service_requests = db.relationship(
        "ServiceRequest", back_populates="customer",
        foreign_keys="ServiceRequest.customer_id", lazy=True, passive_deletes=True,
    )
    quotes_sent = db.relationship(
        "ServiceQuote", back_populates="provider",
        foreign_keys="ServiceQuote.provider_id", lazy=True, passive_deletes=True,
    )
    schedule_slots = db.relationship(
        "ServiceScheduleSlot", back_populates="provider",
        cascade="all, delete-orphan", lazy=True,
    )
    reviews_written = db.relationship(
        "Review", back_populates="author",
        foreign_keys="Review.author_id", lazy=True, passive_deletes=True,
    )
    orders_as_provider = db.relationship(
        "Order", back_populates="provider",
        foreign_keys="Order.provider_id", lazy=True, passive_deletes=True,
    )
    coupon_redemptions = db.relationship(
        "CouponRedemption", back_populates="user", lazy=True, passive_deletes=True,
    )

    def check_password(self, password: str) -> bool:
        return check_password_hash(self.password_hash, password)

    @property
    def is_provider(self) -> bool:
        return self.role == UserRole.PROVIDER

    @property
    def is_store(self) -> bool:
        return self.role == UserRole.MERCHANT

    def __repr__(self):
        return f"<User id={self.id} role={self.role}>"


# ═══════════════════════════════════════════════════════════════
# CATEGORIA
# ═══════════════════════════════════════════════════════════════

class Category(TimestampMixin, db.Model):
    __tablename__ = "categories"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), unique=True, nullable=False)
    slug = db.Column(db.String(120), unique=True, nullable=False, index=True)
    kind = db.Column(db.String(20), default=CategoryKind.BOTH,
                     nullable=False, index=True)
    icon = db.Column(db.String(80))
    description = db.Column(db.Text)
    active = db.Column(db.Boolean, default=True, nullable=False)

    stores = db.relationship("Store", back_populates="category", lazy=True)
    products = db.relationship("Product", back_populates="category", lazy=True)
    services = db.relationship("Service", back_populates="category", lazy=True)
    service_requests = db.relationship(
        "ServiceRequest", back_populates="category", lazy=True,
    )

    def __repr__(self):
        return f"<Category {self.slug} kind={self.kind}>"


# ═══════════════════════════════════════════════════════════════
# STORE
# ═══════════════════════════════════════════════════════════════

class Store(TimestampMixin, db.Model):
    __tablename__ = "stores"

    id = db.Column(db.Integer, primary_key=True)
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"),
                         nullable=False, index=True)
    category_id = db.Column(db.Integer, db.ForeignKey("categories.id"),
                            nullable=False, index=True)
    name = db.Column(db.String(140), nullable=False, index=True)
    slug = db.Column(db.String(160), unique=True, index=True)
    description = db.Column(db.Text)
    image_url = db.Column(db.Text)

    address = db.Column(db.String(255))
    city = db.Column(db.String(100), index=True)
    state = db.Column(db.String(2))
    zip_code = db.Column(db.String(20))
    latitude = db.Column(db.Numeric(10, 7))
    longitude = db.Column(db.Numeric(10, 7))
    delivery_radius_km = db.Column(db.Numeric(5, 2), default=Decimal("5.00"))

    commission_rate = db.Column(db.Numeric(5, 4),
                                default=Decimal("0.1200"), nullable=False)

    active = db.Column(db.Boolean, default=True, nullable=False)
    accepts_orders = db.Column(db.Boolean, default=True, nullable=False)
    accepts_appointments = db.Column(db.Boolean, default=False, nullable=False)
    accepts_services = db.Column(db.Boolean, default=False, nullable=False)

    owner = db.relationship("User", back_populates="stores")
    category = db.relationship("Category", back_populates="stores")
    products = db.relationship("Product", back_populates="store", lazy=True)
    services = db.relationship("Service", back_populates="store", lazy=True)

    def __repr__(self):
        return f"<Store id={self.id} name={self.name!r}>"


# ═══════════════════════════════════════════════════════════════
# PRODUCT / STOCK
# ═══════════════════════════════════════════════════════════════

class Product(TimestampMixin, db.Model):
    __tablename__ = "products"
    __table_args__ = (
        db.CheckConstraint("price >= 0", name="ck_product_price_nonnegative"),
        db.CheckConstraint("stock >= 0", name="ck_product_stock_nonnegative"),
    )

    id = db.Column(db.Integer, primary_key=True)
    store_id = db.Column(db.Integer, db.ForeignKey("stores.id"),
                         nullable=False, index=True)
    category_id = db.Column(db.Integer, db.ForeignKey("categories.id"),
                            nullable=False, index=True)
    name = db.Column(db.String(160), nullable=False, index=True)
    description = db.Column(db.Text)
    sku = db.Column(db.String(80), unique=True, index=True)
    price = db.Column(db.Numeric(12, 2), nullable=False)
    stock = db.Column(db.Integer, default=0, nullable=False)
    minimum_stock = db.Column(db.Integer, default=5, nullable=False)
    image_url = db.Column(db.Text)
    active = db.Column(db.Boolean, default=True, nullable=False)

    store = db.relationship("Store", back_populates="products")
    category = db.relationship("Category", back_populates="products")
    stock_movements = db.relationship(
        "StockMovement", back_populates="product", lazy=True,
    )

    def __repr__(self):
        return f"<Product id={self.id} name={self.name!r}>"


class StockMovement(TimestampMixin, db.Model):
    """Ledger de estoque: cada entrada/saída preserva saldo anterior e novo."""
    __tablename__ = "stock_movements"
    __table_args__ = (
        db.Index("ix_stock_movement_product_created", "product_id", "created_at"),
        db.Index("ix_stock_movement_actor_created", "actor_id", "created_at"),
        db.CheckConstraint(
            "type IN ('initial','purchase','sale','return_in','return_out',"
            "'loss','internal_use','adjustment')",
            name="ck_stock_movement_type_valid",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    product_id = db.Column(
        db.Integer, db.ForeignKey("products.id"), nullable=False, index=True,
    )
    actor_id = db.Column(
        db.Integer, db.ForeignKey("users.id"), nullable=True, index=True,
    )
    type = db.Column(db.String(30), nullable=False, index=True)
    quantity = db.Column(db.Integer, nullable=False)
    stock_before = db.Column(db.Integer, nullable=False)
    stock_after = db.Column(db.Integer, nullable=False)
    reason = db.Column(db.String(255))
    reference_type = db.Column(db.String(30))
    reference_id = db.Column(db.Integer, index=True)

    product = db.relationship("Product", back_populates="stock_movements")
    actor = db.relationship("User", foreign_keys=[actor_id])


# ═══════════════════════════════════════════════════════════════
# SERVICE / PROVIDER
# ═══════════════════════════════════════════════════════════════

class Service(TimestampMixin, db.Model):
    __tablename__ = "services"
    __table_args__ = (
        db.CheckConstraint(
            "(price IS NULL OR price >= 0) AND "
            "(hourly_rate IS NULL OR hourly_rate >= 0)",
            name="ck_service_price_nonnegative",
        ),
        db.Index("ix_service_provider_active", "provider_id", "active"),
        db.Index("ix_service_category_active", "category_id", "active"),
    )

    id = db.Column(db.Integer, primary_key=True)

    provider_id = db.Column(db.Integer, db.ForeignKey("users.id"),
                            nullable=False, index=True)
    store_id = db.Column(db.Integer, db.ForeignKey("stores.id"),
                         nullable=True, index=True)
    category_id = db.Column(db.Integer, db.ForeignKey("categories.id"),
                            nullable=False, index=True)

    title = db.Column(db.String(160), nullable=False, index=True)
    description = db.Column(db.Text)
    image_url = db.Column(db.Text)

    pricing_model = db.Column(db.String(20),
                              default=ServicePricingModel.ON_QUOTE,
                              nullable=False, index=True)
    price = db.Column(db.Numeric(12, 2))
    hourly_rate = db.Column(db.Numeric(12, 2))
    min_hours = db.Column(db.Integer)
    visit_fee = db.Column(db.Numeric(12, 2),
                          default=Decimal("0.00"), nullable=False)
    duration_minutes = db.Column(db.Integer)

    modality = db.Column(db.String(20),
                         default=ServiceModality.IN_PERSON,
                         nullable=False, index=True)

    rating_avg = db.Column(db.Numeric(3, 2),
                           default=Decimal("0.00"), nullable=False)
    rating_count = db.Column(db.Integer, default=0, nullable=False)

    active = db.Column(db.Boolean, default=True, nullable=False)

    provider = db.relationship(
        "User", back_populates="services_offered",
        foreign_keys=[provider_id],
    )
    store = db.relationship("Store", back_populates="services")
    category = db.relationship("Category", back_populates="services")
    quotes = db.relationship("ServiceQuote", back_populates="service", lazy=True)

    def __repr__(self):
        return f"<Service id={self.id} title={self.title!r}>"


class ServiceProviderProfile(TimestampMixin, db.Model):
    __tablename__ = "service_provider_profiles"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"),
                        unique=True, nullable=False, index=True)

    headline = db.Column(db.String(120))
    bio = db.Column(db.Text)
    years_experience = db.Column(db.Integer)

    offers_remote = db.Column(db.Boolean, default=False, nullable=False)
    offers_in_person = db.Column(db.Boolean, default=True, nullable=False)
    service_radius_km = db.Column(db.Numeric(5, 2), default=Decimal("10.00"))
    city = db.Column(db.String(100), index=True)
    state = db.Column(db.String(2))
    latitude = db.Column(db.Numeric(10, 7))
    longitude = db.Column(db.Numeric(10, 7))

    verification_status = db.Column(
        db.String(20), default=VerificationStatus.UNVERIFIED,
        nullable=False, index=True,
    )
    verified_at = db.Column(db.DateTime)
    document_front_url = db.Column(db.Text)
    document_back_url = db.Column(db.Text)
    selfie_url = db.Column(db.Text)
    certification_urls = db.Column(db.JSON)

    is_available = db.Column(db.Boolean, default=False,
                             nullable=False, index=True)

    rating_avg = db.Column(db.Numeric(3, 2),
                           default=Decimal("0.00"), nullable=False)
    rating_count = db.Column(db.Integer, default=0, nullable=False)
    completed_jobs = db.Column(db.Integer, default=0, nullable=False)

    user = db.relationship("User", back_populates="provider_profile")

    def __repr__(self):
        return f"<ServiceProviderProfile user_id={self.user_id}>"


class ServiceRequest(TimestampMixin, db.Model):
    __tablename__ = "service_requests"
    __table_args__ = (
        db.Index("ix_svc_req_status_created", "status", "created_at"),
        db.Index("ix_svc_req_customer_status", "customer_id", "status"),
    )

    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey("users.id"),
                            nullable=False, index=True)
    category_id = db.Column(db.Integer, db.ForeignKey("categories.id"),
                            nullable=False, index=True)

    title = db.Column(db.String(160), nullable=False)
    description = db.Column(db.Text, nullable=False)

    modality = db.Column(db.String(20), default=ServiceModality.IN_PERSON,
                         nullable=False, index=True)
    address = db.Column(db.String(255))
    city = db.Column(db.String(100), index=True)
    state = db.Column(db.String(2))
    latitude = db.Column(db.Numeric(10, 7))
    longitude = db.Column(db.Numeric(10, 7))
    desired_at = db.Column(db.DateTime, index=True)

    budget_max = db.Column(db.Numeric(12, 2))
    quotes_count = db.Column(db.Integer, default=0, nullable=False)

    status = db.Column(db.String(20),
                       default=ServiceRequestStatus.OPEN,
                       nullable=False, index=True)
    expires_at = db.Column(db.DateTime)

    customer = db.relationship(
        "User", back_populates="service_requests",
        foreign_keys=[customer_id],
    )
    category = db.relationship("Category", back_populates="service_requests")
    quotes = db.relationship("ServiceQuote", back_populates="request",
                             cascade="all, delete-orphan", lazy=True)
    orders = db.relationship("Order", back_populates="service_request", lazy=True)

    def __repr__(self):
        return f"<ServiceRequest id={self.id} status={self.status}>"


class ServiceQuote(TimestampMixin, db.Model):
    __tablename__ = "service_quotes"
    __table_args__ = (
        db.UniqueConstraint("request_id", "provider_id",
                            name="uq_quote_request_provider"),
        db.CheckConstraint("amount >= 0", name="ck_quote_amount_nonnegative"),
    )

    id = db.Column(db.Integer, primary_key=True)
    request_id = db.Column(db.Integer,
                           db.ForeignKey("service_requests.id"),
                           nullable=False, index=True)
    provider_id = db.Column(db.Integer, db.ForeignKey("users.id"),
                            nullable=False, index=True)
    service_id = db.Column(db.Integer, db.ForeignKey("services.id"),
                           nullable=True, index=True)

    amount = db.Column(db.Numeric(12, 2), nullable=False)
    visit_fee = db.Column(db.Numeric(12, 2),
                          default=Decimal("0.00"), nullable=False)
    estimated_duration_min = db.Column(db.Integer)
    message = db.Column(db.Text)

    status = db.Column(db.String(20), default=QuoteStatus.SENT,
                       nullable=False, index=True)
    expires_at = db.Column(db.DateTime)
    accepted_at = db.Column(db.DateTime)
    rejected_at = db.Column(db.DateTime)

    request = db.relationship("ServiceRequest", back_populates="quotes")
    provider = db.relationship(
        "User", back_populates="quotes_sent",
        foreign_keys=[provider_id],
    )
    service = db.relationship("Service", back_populates="quotes")

    def __repr__(self):
        return f"<ServiceQuote id={self.id} status={self.status}>"


class ServiceScheduleSlot(TimestampMixin, db.Model):
    __tablename__ = "service_schedule_slots"
    __table_args__ = (
        db.Index("ix_slot_provider_start", "provider_id", "start_at"),
        db.CheckConstraint("end_at > start_at", name="ck_slot_time_order"),
    )

    id = db.Column(db.Integer, primary_key=True)
    provider_id = db.Column(db.Integer, db.ForeignKey("users.id"),
                            nullable=False, index=True)
    start_at = db.Column(db.DateTime, nullable=False, index=True)
    end_at = db.Column(db.DateTime, nullable=False)
    status = db.Column(db.String(20), default=ScheduleSlotStatus.FREE,
                       nullable=False, index=True)
    order_id = db.Column(db.Integer,
                         db.ForeignKey("orders.id", ondelete="SET NULL"),
                         nullable=True, index=True)

    provider = db.relationship("User", back_populates="schedule_slots")
    order = db.relationship("Order", foreign_keys=[order_id])


# ═══════════════════════════════════════════════════════════════
# CART
# ═══════════════════════════════════════════════════════════════

class Cart(TimestampMixin, db.Model):
    __tablename__ = "carts"

    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey("users.id"),
                            unique=True, nullable=False, index=True)

    customer = db.relationship("User", back_populates="cart")
    items = db.relationship("CartItem", back_populates="cart",
                            cascade="all, delete-orphan", lazy=True)


class CartItem(TimestampMixin, db.Model):
    __tablename__ = "cart_items"
    __table_args__ = (
        db.CheckConstraint("quantity > 0", name="ck_cart_item_qty_positive"),
        db.CheckConstraint(
            "(product_id IS NOT NULL AND service_id IS NULL) OR "
            "(product_id IS NULL AND service_id IS NOT NULL)",
            name="ck_cart_item_exactly_one_subject",
        ),
        db.UniqueConstraint("cart_id", "product_id", name="uq_cart_product"),
        db.UniqueConstraint("cart_id", "service_id", name="uq_cart_service"),
    )

    id = db.Column(db.Integer, primary_key=True)
    cart_id = db.Column(db.Integer, db.ForeignKey("carts.id"),
                        nullable=False, index=True)
    product_id = db.Column(db.Integer, db.ForeignKey("products.id"),
                           nullable=True, index=True)
    service_id = db.Column(db.Integer, db.ForeignKey("services.id"),
                           nullable=True, index=True)
    quantity = db.Column(db.Integer, default=1, nullable=False)

    cart = db.relationship("Cart", back_populates="items")
    product = db.relationship("Product")
    service = db.relationship("Service")


# ═══════════════════════════════════════════════════════════════
# COUPON / REDEMPTION
# ═══════════════════════════════════════════════════════════════

class CouponType:
    PERCENTAGE = "percentage"
    FIXED = "fixed"
    ALL = {PERCENTAGE, FIXED}


class CouponAppliesTo:
    ALL = "all"
    PRODUCTS = "products"
    SERVICES = "services"
    OPTIONS = {ALL, PRODUCTS, SERVICES}


class Coupon(TimestampMixin, db.Model):
    """Cupom de desconto com limites globais e por cliente."""
    __tablename__ = "coupons"
    __table_args__ = (
        db.CheckConstraint(
            "type IN ('percentage','fixed')",
            name="ck_coupon_type_valid",
        ),
        db.CheckConstraint(
            "applies_to IN ('all','products','services')",
            name="ck_coupon_applies_to_valid",
        ),
        db.CheckConstraint("value > 0", name="ck_coupon_value_positive"),
        db.CheckConstraint(
            "per_user_limit > 0", name="ck_coupon_per_user_limit_positive",
        ),
        db.CheckConstraint(
            "used_count >= 0", name="ck_coupon_used_count_nonnegative",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(40), nullable=False, unique=True, index=True)
    description = db.Column(db.String(255), nullable=False)
    type = db.Column(db.String(20), nullable=False, default=CouponType.PERCENTAGE)
    applies_to = db.Column(db.String(20), nullable=False, default=CouponAppliesTo.ALL)
    value = db.Column(db.Numeric(12, 2), nullable=False)
    min_order_value = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal("0.00"))
    max_discount = db.Column(db.Numeric(12, 2))
    usage_limit = db.Column(db.Integer)
    per_user_limit = db.Column(db.Integer, nullable=False, default=1)
    used_count = db.Column(db.Integer, nullable=False, default=0)
    starts_at = db.Column(db.DateTime)
    expires_at = db.Column(db.DateTime)
    active = db.Column(db.Boolean, nullable=False, default=True)

    # back_populates (não backref) — CouponRedemption declara o lado oposto.
    redemptions = db.relationship(
        "CouponRedemption", back_populates="coupon", lazy=True,
        passive_deletes=True,
    )

    def is_valid_now(self):
        now = utcnow()
        if not self.active:
            return False
        if self.starts_at and self.starts_at > now:
            return False
        if self.expires_at and self.expires_at < now:
            return False
        if self.usage_limit is not None and self.used_count >= self.usage_limit:
            return False
        if self.type not in CouponType.ALL or self.applies_to not in CouponAppliesTo.OPTIONS:
            return False
        return self.value > 0 and self.per_user_limit > 0

    def calculate_discount(self, subtotal):
        base = Decimal(str(subtotal))
        if base <= 0 or self.value <= 0:
            return Decimal("0.00")
        if self.type == CouponType.PERCENTAGE:
            discount = base * self.value / Decimal("100")
        elif self.type == CouponType.FIXED:
            discount = min(base, self.value)
        else:
            return Decimal("0.00")
        if self.max_discount is not None:
            discount = min(discount, self.max_discount)
        return min(base, discount).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )


class CouponRedemption(TimestampMixin, db.Model):
    """Registra cada uso de cupom.

    Em checkout multi-loja, cria 1 linha por pedido (para saber quanto cada
    loja perdeu) mas compartilha o mesmo `checkout_ref`.

    FKs usam `ondelete="RESTRICT"` + `passive_deletes=True` no lado `Order`:
    o registro é auditoria e não deve ser apagado nem nulificado em cascata.
    Hard-delete de `Order` exige remover `CouponRedemption` antes — decisão
    explícita para não perder trilha de desconto aplicado.
    """
    __tablename__ = "coupon_redemptions"
    __table_args__ = (
        db.UniqueConstraint("coupon_id", "order_id",
                            name="uq_coupon_redemption_order"),
        db.Index("ix_coupon_redemption_coupon_user",
                 "coupon_id", "user_id"),
        db.Index("ix_coupon_redemption_checkout",
                 "coupon_id", "checkout_ref"),
        db.CheckConstraint(
            "discount_amount >= 0",
            name="ck_coupon_redemption_discount_nonnegative",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    coupon_id = db.Column(
        db.Integer,
        db.ForeignKey("coupons.id", ondelete="RESTRICT"),
        nullable=False, index=True,
    )
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False, index=True,
    )
    order_id = db.Column(
        db.Integer,
        db.ForeignKey("orders.id", ondelete="RESTRICT"),
        nullable=False, index=True,
    )
    checkout_ref = db.Column(db.String(64), nullable=False, index=True)

    discount_amount = db.Column(db.Numeric(12, 2), nullable=False)

    coupon = db.relationship("Coupon", back_populates="redemptions")
    user = db.relationship("User", back_populates="coupon_redemptions")
    order = db.relationship("Order", back_populates="coupon_redemptions")


# ═══════════════════════════════════════════════════════════════
# ORDER
# ═══════════════════════════════════════════════════════════════

class Order(TimestampMixin, db.Model):
    __tablename__ = "orders"
    __table_args__ = (
        db.Index("ix_order_type_status_created", "type", "status", "created_at"),
        db.Index("ix_order_provider_status", "provider_id", "status"),
        db.CheckConstraint(
            "total_amount >= 0", name="ck_order_total_nonnegative",
        ),
        db.CheckConstraint(
            "discount_amount >= 0", name="ck_order_discount_nonnegative",
        ),
        db.CheckConstraint(
            "type IN ('product','service')", name="ck_order_type_valid",
        ),
        db.CheckConstraint(
            "payment_method IS NULL OR "
            "payment_method IN ('cash','pix','card_online')",
            name="ck_order_payment_method_valid",
        ),
    )

    TRANSITIONS = {
        OrderStatus.PENDING: {
            OrderStatus.CONFIRMED,
            OrderStatus.OUT_FOR_DELIVERY,
            OrderStatus.CANCELLED,
        },
        OrderStatus.CONFIRMED: {
            OrderStatus.PREPARING,
            OrderStatus.READY,
            OrderStatus.OUT_FOR_DELIVERY,
            OrderStatus.CANCELLED,
        },
        OrderStatus.PREPARING: {
            OrderStatus.READY,
            OrderStatus.OUT_FOR_DELIVERY,
            OrderStatus.CANCELLED,
        },
        OrderStatus.READY: {
            OrderStatus.PICKED_UP,
            OrderStatus.OUT_FOR_DELIVERY,
            OrderStatus.CANCELLED,
        },
        OrderStatus.PICKED_UP: {
            OrderStatus.OUT_FOR_DELIVERY,
            OrderStatus.DELIVERED,
        },
        OrderStatus.OUT_FOR_DELIVERY: {
            OrderStatus.DELIVERED,
            # Rota de exceção (cliente ausente, endereço inválido) sem
            # reviver o pedido.
            OrderStatus.UNDER_REVIEW,
        },
        OrderStatus.SCHEDULED: {
            OrderStatus.IN_PROGRESS,
            # Concluir agendamento conclui o pedido direto (lote 1): sem
            # esta transição o prestador nunca recebia pelo serviço.
            OrderStatus.COMPLETED,
            OrderStatus.CANCELLED,
        },
        OrderStatus.IN_PROGRESS: {
            OrderStatus.COMPLETED,
            OrderStatus.CANCELLED,
        },
        OrderStatus.DELIVERED: set(),
        OrderStatus.COMPLETED: set(),
        OrderStatus.CANCELLED: set(),
        OrderStatus.UNDER_REVIEW: {
            OrderStatus.CANCELLED,
            OrderStatus.COMPLETED,
        },
    }

    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(
        db.String(24), unique=True, index=True, nullable=False,
        default=generate_order_code,
    )

    customer_id = db.Column(db.Integer, db.ForeignKey("users.id"),
                            nullable=False, index=True)
    type = db.Column(db.String(20), default=OrderType.PRODUCT,
                     nullable=False, index=True)

    provider_id = db.Column(db.Integer, db.ForeignKey("users.id"),
                            nullable=True, index=True)
    service_request_id = db.Column(
        db.Integer,
        db.ForeignKey("service_requests.id", ondelete="SET NULL"),
        nullable=True, index=True,
    )

    status = db.Column(db.String(30), default=OrderStatus.PENDING,
                       nullable=False, index=True)
    payment_status = db.Column(db.String(30), default=PaymentStatus.PENDING,
                               nullable=False, index=True)
    payment_method = db.Column(db.String(40))
    # Grupo do checkout multi-loja: todos os pedidos criados no mesmo
    # checkout compartilham o ref (troca de método de pagamento age no
    # grupo inteiro, nunca misto). NULL em pedidos legados/serviço —
    # nesses, o grupo é inferido pela cobrança consolidada/cupom.
    checkout_ref = db.Column(db.String(64), nullable=True, index=True)
    # Última troca de método de pagamento: a expiração de reserva conta
    # o prazo a partir da troca, não da criação (cash→pix não expira
    # pelo prazo online vencido durante o período em dinheiro).
    payment_method_changed_at = db.Column(db.DateTime, nullable=True)
    coupon_id = db.Column(
        db.Integer,
        db.ForeignKey("coupons.id", ondelete="SET NULL"),
        nullable=True, index=True,
    )

    subtotal = db.Column(db.Numeric(12, 2),
                         default=Decimal("0.00"), nullable=False)
    delivery_fee = db.Column(db.Numeric(12, 2),
                             default=Decimal("0.00"), nullable=False)
    visit_fee = db.Column(db.Numeric(12, 2),
                          default=Decimal("0.00"), nullable=False)
    discount_amount = db.Column(db.Numeric(12, 2),
                                default=Decimal("0.00"), nullable=False)
    total_amount = db.Column(db.Numeric(12, 2),
                             default=Decimal("0.00"), nullable=False)
    commission_value = db.Column(db.Numeric(12, 2),
                                 default=Decimal("0.00"), nullable=False)

    address = db.Column(db.String(255))
    notes = db.Column(db.Text)

    scheduled_for = db.Column(db.DateTime, index=True)
    estimated_duration_min = db.Column(db.Integer)
    payment_release_at = db.Column(db.DateTime)

    ready_at = db.Column(db.DateTime)
    picked_up_at = db.Column(db.DateTime)
    delivered_at = db.Column(db.DateTime)
    started_at = db.Column(db.DateTime)
    completed_at = db.Column(db.DateTime)
    cancelled_at = db.Column(db.DateTime)
    cancellation_reason = db.Column(db.Text)
    # Devolução única de estoque/cupom no cancelamento (lote 1): a flag
    # impede devolver 2x em retry/concorrência de webhook e cancelamento.
    stock_returned = db.Column(db.Boolean, nullable=False, default=False,
                               server_default="false")
    # Saldo estornado acumulado (lote 2): valida estorno parcial contra
    # total_amount - refunded_amount.
    refunded_amount = db.Column(db.Numeric(12, 2), nullable=False,
                                default=Decimal("0.00"),
                                server_default="0")
    coupon_returned = db.Column(db.Boolean, nullable=False, default=False,
                                server_default="false")

    customer = db.relationship(
        "User", back_populates="orders", foreign_keys=[customer_id],
    )
    coupon = db.relationship("Coupon", foreign_keys=[coupon_id])
    coupon_redemptions = db.relationship(
        "CouponRedemption", back_populates="order", lazy=True,
        # FK order_id é RESTRICT: ORM não nulifica, banco recusa DELETE.
        passive_deletes=True,
    )
    provider = db.relationship(
        "User", back_populates="orders_as_provider",
        foreign_keys=[provider_id],
    )
    items = db.relationship("OrderItem", back_populates="order",
                            cascade="all, delete-orphan", lazy=True)
    delivery = db.relationship("Delivery", back_populates="order",
                               uselist=False, cascade="all, delete-orphan")
    service_request = db.relationship("ServiceRequest", back_populates="orders")
    reviews = db.relationship(
        "Review", back_populates="order", lazy=True, passive_deletes=True,
    )
    transactions = db.relationship(
        "Transaction", back_populates="order", lazy=True, passive_deletes=True,
    )

    @property
    def is_product_order(self) -> bool:
        return self.type == OrderType.PRODUCT

    @property
    def is_service_order(self) -> bool:
        return self.type == OrderType.SERVICE

    @property
    def original_total(self) -> Decimal:
        """Total antes do cupom.

        Deriva de `subtotal + delivery_fee + visit_fee` quando as
        componentes estão preenchidas (caso normal). Cai em
        `total_amount + discount_amount` para linhas legadas em que
        `subtotal` pode não refletir o valor real cobrado.
        """
        components = (
            self.subtotal
            + self.delivery_fee
            + (self.visit_fee or Decimal("0"))
        )
        if components > 0:
            return components
        return self.total_amount + self.discount_amount

    def can_transition_to(self, new_status: str) -> bool:
        """Valida transição de estado. Idempotente: mesmo status → True."""
        if new_status == self.status:
            return True
        return new_status in self.TRANSITIONS.get(self.status, set())

    def __repr__(self):
        return f"<Order id={self.id} type={self.type} status={self.status}>"


class OrderItem(TimestampMixin, db.Model):
    __tablename__ = "order_items"
    __table_args__ = (
        db.CheckConstraint("quantity > 0", name="ck_order_item_qty_positive"),
        db.CheckConstraint(
            "(product_id IS NOT NULL AND service_id IS NULL) OR "
            "(product_id IS NULL AND service_id IS NOT NULL)",
            name="ck_order_item_exactly_one_subject",
        ),
        db.CheckConstraint(
            "(item_type = 'product' AND product_id IS NOT NULL AND service_id IS NULL) OR "
            "(item_type = 'service' AND service_id IS NOT NULL AND product_id IS NULL)",
            name="ck_order_item_type_matches_subject",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey("orders.id"),
                         nullable=False, index=True)
    product_id = db.Column(db.Integer, db.ForeignKey("products.id"),
                           nullable=True, index=True)
    service_id = db.Column(db.Integer, db.ForeignKey("services.id"),
                           nullable=True, index=True)

    item_name = db.Column(db.String(160), nullable=False)
    item_type = db.Column(db.String(20), nullable=False)

    quantity = db.Column(db.Integer, default=1, nullable=False)
    unit_price = db.Column(db.Numeric(12, 2), nullable=False)
    total_price = db.Column(db.Numeric(12, 2), nullable=False)

    order = db.relationship("Order", back_populates="items")
    product = db.relationship("Product")
    service = db.relationship("Service")


# ═══════════════════════════════════════════════════════════════
# APPOINTMENT / DRIVER / DELIVERY
# ═══════════════════════════════════════════════════════════════

class Appointment(TimestampMixin, db.Model):
    __tablename__ = "appointments"

    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey("users.id"),
                            nullable=False, index=True)
    service_id = db.Column(db.Integer, db.ForeignKey("services.id"),
                           nullable=False, index=True)
    provider_id = db.Column(db.Integer, db.ForeignKey("users.id"),
                            nullable=False, index=True)
    order_id = db.Column(db.Integer,
                         db.ForeignKey("orders.id", ondelete="SET NULL"),
                         nullable=True, index=True)
    scheduled_at = db.Column(db.DateTime, nullable=False, index=True)
    status = db.Column(db.String(30), default=AppointmentStatus.PENDING,
                       nullable=False, index=True)
    notes = db.Column(db.Text)

    customer = db.relationship(
        "User", back_populates="appointments",
        foreign_keys=[customer_id],
    )
    provider = db.relationship("User", foreign_keys=[provider_id])
    service = db.relationship("Service")
    order = db.relationship("Order", foreign_keys=[order_id])


class DriverProfile(TimestampMixin, db.Model):
    __tablename__ = "driver_profiles"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"),
                        unique=True, nullable=False, index=True)
    document = db.Column(db.String(30), unique=True, nullable=False)
    license_number = db.Column(db.String(40), unique=True, nullable=False)
    vehicle_type = db.Column(db.String(30), nullable=False)
    vehicle_plate = db.Column(db.String(12), unique=True, nullable=False)
    available = db.Column(db.Boolean, default=False, nullable=False, index=True)
    approved = db.Column(db.Boolean, default=False, nullable=False, index=True)
    current_latitude = db.Column(db.Numeric(10, 7))
    current_longitude = db.Column(db.Numeric(10, 7))
    city = db.Column(db.String(100), index=True)

    user = db.relationship("User", back_populates="driver_profile")


class Delivery(TimestampMixin, db.Model):
    __tablename__ = "deliveries"
    __table_args__ = (
        db.CheckConstraint("delivery_fee >= 0", name="ck_delivery_fee_nonnegative"),
    )

    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey("orders.id"),
                         unique=True, nullable=False, index=True)
    driver_id = db.Column(db.Integer, db.ForeignKey("users.id"),
                          nullable=True, index=True)
    status = db.Column(db.String(30), default=DeliveryStatus.AWAITING_DRIVER,
                       nullable=False, index=True)
    pickup_address = db.Column(db.String(255))
    delivery_address = db.Column(db.String(255), nullable=False)
    delivery_fee = db.Column(db.Numeric(12, 2),
                             default=Decimal("0.00"), nullable=False)
    distance_km = db.Column(db.Numeric(6, 2))
    accepted_at = db.Column(db.DateTime)
    picked_up_at = db.Column(db.DateTime)
    delivered_at = db.Column(db.DateTime)
    cancelled_at = db.Column(db.DateTime)
    # Confirmação de recebimento em dinheiro na entrega (lote 1).
    cash_received_at = db.Column(db.DateTime)
    cash_received_by_id = db.Column(
        db.Integer, db.ForeignKey("users.id", name="fk_deliveries_cash_received_by"),
                                    nullable=True, index=True)

    order = db.relationship("Order", back_populates="delivery")
    driver = db.relationship("User", back_populates="deliveries",
                             foreign_keys=[driver_id])


# ═══════════════════════════════════════════════════════════════
# REVIEW / TRANSACTION / PAYOUT / INCIDENT / AUDIT
# ═══════════════════════════════════════════════════════════════

class Review(TimestampMixin, db.Model):
    __tablename__ = "reviews"
    __table_args__ = (
        db.UniqueConstraint("order_id", "author_id", "target_type",
                            name="uq_review_per_author_target"),
        db.CheckConstraint("score BETWEEN 1 AND 5", name="ck_review_score"),
        db.Index("ix_review_target", "target_type", "target_id"),
    )

    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey("orders.id"),
                         nullable=False, index=True)
    author_id = db.Column(db.Integer, db.ForeignKey("users.id"),
                          nullable=False, index=True)
    target_type = db.Column(db.String(20), nullable=False, index=True)
    target_id = db.Column(db.Integer, nullable=False, index=True)
    score = db.Column(db.SmallInteger, nullable=False)
    comment = db.Column(db.Text)

    order = db.relationship("Order", back_populates="reviews")
    author = db.relationship(
        "User", back_populates="reviews_written",
        foreign_keys=[author_id],
    )


class Transaction(TimestampMixin, db.Model):
    __tablename__ = "transactions"
    __table_args__ = (
        db.Index("ix_tx_beneficiary", "beneficiary", "beneficiary_id"),
        db.CheckConstraint(
            "type IN ('commission','store_receivable','delivery_fee',"
            "'provider_receivable','refund')",
            name="ck_transaction_type_valid",
        ),
        db.CheckConstraint(
            "status IN ('pending','settled','refunded','failed')",
            name="ck_transaction_status_valid",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey("orders.id"),
                         nullable=True, index=True)
    type = db.Column(db.String(30), nullable=False, index=True)
    amount = db.Column(db.Numeric(12, 2), nullable=False)
    beneficiary = db.Column(db.String(20), nullable=False, index=True)
    beneficiary_id = db.Column(db.Integer, db.ForeignKey("users.id"),
                               nullable=True, index=True)
    status = db.Column(db.String(20), default=TransactionStatus.PENDING,
                       nullable=False, index=True)
    settled_at = db.Column(db.DateTime)
    # Origem do lançamento (lote 2): estorno/chargeback/ajuste de
    # liquidação. reference_key única = idempotência do estorno.
    reference_type = db.Column(db.String(30), nullable=True, index=True)
    reference_key = db.Column(db.String(120), nullable=True, unique=True)

    order = db.relationship("Order", back_populates="transactions")


class Payout(TimestampMixin, db.Model):
    __tablename__ = "payouts"

    id = db.Column(db.Integer, primary_key=True)
    beneficiary = db.Column(db.String(20), nullable=False, index=True)
    beneficiary_id = db.Column(db.Integer, db.ForeignKey("users.id"),
                               nullable=False, index=True)
    period_start = db.Column(db.Date, nullable=False)
    period_end = db.Column(db.Date, nullable=False)
    gross_amount = db.Column(db.Numeric(12, 2), nullable=False)
    fees = db.Column(db.Numeric(12, 2), default=Decimal("0.00"), nullable=False)
    net_amount = db.Column(db.Numeric(12, 2), nullable=False)
    status = db.Column(db.String(20), default="open", nullable=False, index=True)
    paid_at = db.Column(db.DateTime)
    receipt_url = db.Column(db.Text)


class Incident(TimestampMixin, db.Model):
    __tablename__ = "incidents"

    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey("orders.id"),
                         nullable=True, index=True)
    reported_by = db.Column(db.Integer, db.ForeignKey("users.id"),
                            nullable=False, index=True)
    type = db.Column(db.String(40), nullable=False, index=True)
    status = db.Column(db.String(20), default="open",
                       nullable=False, index=True)
    description = db.Column(db.Text, nullable=False)
    resolution = db.Column(db.Text)
    resolved_at = db.Column(db.DateTime)


class AuditLog(db.Model):
    __tablename__ = "audit_log"
    __table_args__ = (
        db.Index("ix_audit_actor_created", "actor_id", "created_at"),
        db.Index("ix_audit_entity", "entity", "entity_id"),
    )

    id = db.Column(db.Integer, primary_key=True)
    actor_id = db.Column(db.Integer, db.ForeignKey("users.id"),
                         nullable=True, index=True)
    action = db.Column(db.String(60), nullable=False, index=True)
    entity = db.Column(db.String(60), nullable=False, index=True)
    entity_id = db.Column(db.Integer, index=True)
    diff = db.Column(db.JSON)
    ip = db.Column(db.String(45))
    created_at = db.Column(db.DateTime, default=utcnow,
                           nullable=False, index=True)


# ═══════════════════════════════════════════════════════════════
# REFRESH TOKEN
# ═══════════════════════════════════════════════════════════════

class RefreshToken(TimestampMixin, db.Model):
    __tablename__ = "refresh_tokens"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"),
                        nullable=False, index=True)
    # SHA-256 hex do refresh token (nunca o token em texto puro). Tokens
    # emitidos antes do lote 1 param de valer: usuários relogam uma vez.
    token = db.Column(db.String(1024), unique=True, nullable=False, index=True)
    family_id = db.Column(db.String(64), nullable=True, index=True)
    expires_at = db.Column(db.DateTime, nullable=False)
    revoked = db.Column(db.Boolean, default=False, nullable=False)

    user = db.relationship("User", back_populates="refresh_tokens")


# ═══════════════════════════════════════════════════════════════
# ASAAS
# ═══════════════════════════════════════════════════════════════

class AsaasRecipientWallet(TimestampMixin, db.Model):
    __tablename__ = "asaas_recipient_wallets"
    id = db.Column(db.Integer, primary_key=True)
    store_id = db.Column(db.Integer, db.ForeignKey("stores.id"),
                         unique=True, nullable=False)
    wallet_id = db.Column(db.String(100), unique=True, nullable=False)
    enabled = db.Column(db.Boolean, nullable=False, default=False)

    store = db.relationship("Store")


class AsaasCustomer(TimestampMixin, db.Model):
    __tablename__ = "asaas_customers"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"),
                        unique=True, nullable=False)
    external_id = db.Column(db.String(100), unique=True, nullable=False)

    user = db.relationship("User")

class PaymentCharge(db.Model):
    __tablename__ = "payment_charges"

    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey("orders.id"),
                         nullable=False, index=True)
    method = db.Column(db.String(20), nullable=False)        # pix|boleto|card_online
    status = db.Column(db.String(20), nullable=False,
                       default="pending", index=True)        # pending|paid|failed|refunded
    amount = db.Column(db.Numeric(14, 2), nullable=False)
    asaas_payment_id = db.Column(db.String(64), unique=True, index=True)
    asaas_customer_id = db.Column(db.String(64))
    invoice_url = db.Column(db.Text)
    pix_payload = db.Column(db.Text)                         # copia e cola
    pix_qr_image = db.Column(db.Text)                        # base64
    pix_expires_at = db.Column(db.DateTime)
    due_date = db.Column(db.Date)
    paid_at = db.Column(db.DateTime)
    raw_response = db.Column(db.JSON)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow,
                           onupdate=utcnow)


class PaymentWebhookEvent(db.Model):
    __tablename__ = "payment_webhook_events"

    id = db.Column(db.Integer, primary_key=True)
    event_id = db.Column(db.String(160), unique=True, nullable=False,
                         index=True)
    event = db.Column(db.String(80), nullable=False)
    asaas_payment_id = db.Column(db.String(64), index=True)
    payload = db.Column(db.JSON, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)


class AsaasPayment(TimestampMixin, db.Model):
    __tablename__ = "asaas_payments"
    __table_args__ = (
        db.CheckConstraint(
            "amount >= 0", name="ck_asaas_payment_amount_nonnegative",
        ),
        db.CheckConstraint(
            "state IN ("
            "'creating','pending','paid','refunded','overdue','cancelled',"
            "'unknown','partial_refund_review','paid_after_cancel_review',"
            "'cancel_review','gateway_review','partially_refunded',"
            "'chargeback','chargeback_review','refused'"
            ")",
            name="ck_asaas_payment_state_valid",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey("orders.id"),
                         unique=True, nullable=False)
    external_id = db.Column(db.String(100), unique=True, nullable=True)
    state = db.Column(db.String(30), nullable=False,
                      default="creating", index=True)
    billing_type = db.Column(db.String(20), nullable=False)
    amount = db.Column(db.Numeric(12, 2), nullable=False)
    invoice_url = db.Column(db.Text)
    # Preenchidos somente quando ASAAS_SPLIT_ENABLED=true.
    split_wallet_id = db.Column(db.String(100), nullable=True)
    split_percent = db.Column(db.Numeric(8, 4), nullable=True)
    refunded_amount = db.Column(db.Numeric(12, 2), nullable=False,
                                default=Decimal("0.00"), server_default="0")
    error = db.Column(db.Text)

    order = db.relationship("Order")


class AsaasCheckoutPayment(TimestampMixin, db.Model):
    """Uma cobrança Asaas para vários pedidos do mesmo checkout."""
    __tablename__ = "asaas_checkout_payments"
    __table_args__ = (
        db.CheckConstraint(
            "amount >= 0", name="ck_asaas_checkout_amount_nonnegative",
        ),
        db.CheckConstraint(
            "state IN ("
            "'creating','pending','paid','refunded','overdue','cancelled',"
            "'unknown','partial_refund_review','paid_after_cancel_review',"
            "'paid_after_refund_review','cancel_review','gateway_review',"
            "'partially_refunded','chargeback','chargeback_review','refused'"
            ")",
            name="ck_asaas_checkout_state_valid",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    # `customer_id` é o usuário local (não o `cus_` do Asaas). Mantido o
    # nome por compatibilidade; renomear para `user_id` fica para v2.
    customer_id = db.Column(db.Integer, db.ForeignKey("users.id"),
                            nullable=False, index=True)
    external_id = db.Column(db.String(100), unique=True, nullable=True)
    state = db.Column(db.String(30), nullable=False, default="creating", index=True)
    billing_type = db.Column(db.String(20), nullable=False, default="PIX")
    amount = db.Column(db.Numeric(12, 2), nullable=False)
    invoice_url = db.Column(db.Text)
    error = db.Column(db.Text)
    # Split realmente enviado ao gateway neste checkout (lote 1): bloqueia
    # liquidação manual duplicada do repasse da loja.
    split_enabled = db.Column(db.Boolean, nullable=False, default=False,
                              server_default="false")
    refunded_amount = db.Column(db.Numeric(12, 2), nullable=False,
                                default=Decimal("0.00"), server_default="0")

    user = db.relationship("User", foreign_keys=[customer_id])


class AsaasCheckoutOrder(TimestampMixin, db.Model):
    """Vínculo imutável de pedido e rateio financeiro do checkout consolidado.

    Imutável após criação (regra na camada de serviço). `created_at`
    preserva o horário de alocação para auditoria em disputas de rateio
    com a loja; `updated_at` fica parado desde a criação.
    """
    __tablename__ = "asaas_checkout_orders"
    __table_args__ = (
        db.UniqueConstraint("checkout_id", "order_id", name="uq_asaas_checkout_order"),
        db.UniqueConstraint("order_id", name="uq_asaas_order_checkout"),
        db.CheckConstraint(
            "store_subtotal >= 0 AND store_payout >= 0 "
            "AND platform_commission >= 0 AND delivery_fee >= 0",
            name="ck_asaas_checkout_allocation_nonnegative",
        ),
    )
    id = db.Column(db.Integer, primary_key=True)
    checkout_id = db.Column(db.Integer, db.ForeignKey("asaas_checkout_payments.id"),
                            nullable=False, index=True)
    order_id = db.Column(db.Integer, db.ForeignKey("orders.id"),
                         nullable=False, index=True)
    store_id = db.Column(db.Integer, db.ForeignKey("stores.id"),
                         nullable=False, index=True)
    store_subtotal = db.Column(db.Numeric(12, 2), nullable=False)
    store_payout = db.Column(db.Numeric(12, 2), nullable=False)
    platform_commission = db.Column(db.Numeric(12, 2), nullable=False)
    delivery_fee = db.Column(db.Numeric(12, 2), nullable=False)

    checkout = db.relationship("AsaasCheckoutPayment")
    order = db.relationship("Order")
    store = db.relationship("Store")


class AsaasWebhookEvent(db.Model):
    __tablename__ = "asaas_webhook_events"
    id = db.Column(db.String(160), primary_key=True)
    event_type = db.Column(db.String(100), nullable=False)
    payment_id = db.Column(db.String(100), index=True)
    payload = db.Column(db.JSON, nullable=False)
    processed_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    # done    → efeitos aplicados com sucesso
    # failed  → divergência entre payload e gateway; revisão manual
    # ignored → evento reconhecido mas sem efeito de negócio (ex.: SPLIT_DONE)
    processed_status = db.Column(
        db.String(20), nullable=False, default="done", index=True,
    )


# ═══════════════════════════════════════════════════════════════
# MEDIA LIBRARY
# ═══════════════════════════════════════════════════════════════

class MediaAsset(TimestampMixin, db.Model):
    """Imagem reutilizável na biblioteca de mídia do marketplace."""
    __tablename__ = "media_assets"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(160), nullable=False, index=True)
    slug = db.Column(db.String(180), nullable=False, unique=True, index=True)
    image_url = db.Column(db.Text, nullable=False)
    category = db.Column(db.String(80), nullable=False, default="geral", index=True)
    tags = db.Column(db.JSON, nullable=False, default=list, server_default="[]")
    alt_text = db.Column(db.String(300), nullable=True)
    source = db.Column(db.String(80), nullable=False, default="external")
    license = db.Column(db.String(160), nullable=True)
    is_default = db.Column(db.Boolean, nullable=False, default=False, index=True)
    active = db.Column(db.Boolean, nullable=False, default=True, index=True)
    created_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)

    creator = db.relationship("User")

    def to_dict(self):
        return {
            "id": self.id, "name": self.name, "slug": self.slug,
            "image_url": self.image_url, "category": self.category,
            "tags": self.tags or [], "alt_text": self.alt_text,
            "source": self.source, "license": self.license,
            "is_default": self.is_default, "active": self.active,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class MediaAssetUsage(TimestampMixin, db.Model):
    """Vínculo de uma imagem da biblioteca a uma entidade do marketplace."""
    __tablename__ = "media_asset_usages"
    __table_args__ = (db.UniqueConstraint("entity_type", "entity_id", "role", name="uq_media_usage_entity_role"),)

    id = db.Column(db.Integer, primary_key=True)
    asset_id = db.Column(db.Integer, db.ForeignKey("media_assets.id", ondelete="CASCADE"), nullable=False, index=True)
    entity_type = db.Column(db.String(30), nullable=False, index=True)
    entity_id = db.Column(db.Integer, nullable=False, index=True)
    role = db.Column(db.String(30), nullable=False, default="primary")

    asset = db.relationship("MediaAsset", backref=db.backref("usages", cascade="all, delete-orphan", lazy=True))
