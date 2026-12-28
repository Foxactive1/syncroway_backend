import os
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from inspect import signature as _sig
import re
from uuid import uuid4
from zoneinfo import ZoneInfo

import cloudinary.exceptions
import cloudinary.uploader
from flask import Blueprint, current_app, g, jsonify, request
from sqlalchemy import case, func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload
from werkzeug.security import generate_password_hash

from ..auth import (_decode_token, create_tokens, hash_refresh_token,
                    require_auth, require_roles, revoke_token_family,
                    revoke_user_sessions)
from ..extensions import db, limiter
from ..models import (
    Appointment, AppointmentStatus, AsaasCheckoutOrder, AsaasCheckoutPayment,
    AsaasPayment, AuditLog, Cart, CartItem, Category,
    Coupon, CouponAppliesTo, CouponRedemption, CouponType,
    Delivery, DeliveryStatus, DriverProfile, MediaAsset, MediaAssetUsage,
    Order, OrderItem, OrderStatus, OrderType, PaymentMethod, PaymentStatus,
    Product, RefreshToken, Service, ServiceModality, ServicePricingModel,
    ServiceProviderProfile, StockMovement, StockMovementType, Store,
    Transaction, TransactionStatus, TransactionType, User, UserRole,
)
from ..utils import as_bool, iso_utc, money, parse_decimal, utcnow

api_bp = Blueprint("api", __name__)


@api_bp.record_once
def _configure_cloudinary(state):
    cfg = state.app.config
    if cfg.get("CLOUDINARY_CLOUD_NAME"):
        cloudinary.config(
            cloud_name=cfg["CLOUDINARY_CLOUD_NAME"],
            api_key=cfg["CLOUDINARY_API_KEY"],
            api_secret=cfg["CLOUDINARY_API_SECRET"],
            secure=True,
        )


# ═══════════════════════════════════════════════════════════════
# CONSTANTES
# ═══════════════════════════════════════════════════════════════

VALID_USER_ROLES = {
    UserRole.ADMIN,
    UserRole.MERCHANT,
    UserRole.DRIVER,
    UserRole.CUSTOMER,
    UserRole.PROVIDER,
}


def get_store_delivery_fee(store: Store | None) -> Decimal:
    """Lê o frete da loja se existir no modelo; caso contrário usa Config."""
    raw_fee = getattr(store, "delivery_fee", None) if store is not None else None
    if raw_fee is not None:
        return Decimal(str(raw_fee)).quantize(Decimal("0.01"))
    default_fee = current_app.config.get("DELIVERY_FEE_PER_STORE", "7.90")
    return Decimal(str(default_fee)).quantize(Decimal("0.01"))
    
def store_json(store: Store) -> dict:
    return {
        "id": store.id,
        "owner_id": store.owner_id,
        "category_id": store.category_id,
        "name": store.name,
        "slug": store.slug,
        "description": store.description,
        "image_url": store.image_url,
        "address": store.address,
        "city": store.city,
        "state": store.state,
        "zip_code": store.zip_code,
        "latitude": str(store.latitude) if store.latitude is not None else None,
        "longitude": str(store.longitude) if store.longitude is not None else None,
        "delivery_radius_km": str(store.delivery_radius_km or Decimal("5.00")),
        "delivery_fee": str(get_store_delivery_fee(store)),
        "commission_rate": str(store.commission_rate or Decimal("0.1200")),
        "plan_type": getattr(store, "plan_type", "standard"),
        "active": store.active,
        "accepts_orders": store.accepts_orders,
        "accepts_appointments": store.accepts_appointments,
        "accepts_services": store.accepts_services,
    }    
MAX_STORE_DELIVERY_FEE = Decimal("500.00")
MAX_NOTES_LENGTH = 500
DEFAULT_PAYMENT_RELEASE_DAYS = 2

VALID_PAYMENT_METHODS = set(PaymentMethod.ALL)
GATEWAY_PAYMENT_METHODS = set(PaymentMethod.GATEWAY)

MERCHANT_ORDER_STATUSES = {
    OrderStatus.CONFIRMED,
    OrderStatus.PREPARING,
    OrderStatus.READY,
    OrderStatus.CANCELLED,
}

MEDIA_MAX_BYTES = 5 * 1024 * 1024  # 5 MB
MEDIA_ALLOWED_MIME = {"image/jpeg", "image/png", "image/webp", "image/gif"}
MEDIA_ENTITY_TYPES = {"product", "store", "service", "user", "provider"}


# ═══════════════════════════════════════════════════════════════
# PARSERS
# ═══════════════════════════════════════════════════════════════

def parse_iso_datetime(value):
    s = str(value)
    if len(s) > 64:
        raise ValueError("data deve estar em formato ISO 8601 válido")
    try:
        parsed = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise ValueError("data deve estar em formato ISO 8601 válido") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(
            tzinfo=ZoneInfo(current_app.config["DEFAULT_TIMEZONE"])
        )
    return parsed.astimezone(timezone.utc).replace(tzinfo=None)


def parse_period_args(default_days=30):
    period = str(request.args.get("period", "")).strip().lower()
    today = datetime.now(timezone.utc).date()
    presets = {"7d": 7, "30d": 30, "90d": 90}

    def parse_day(value, field):
        try:
            return date.fromisoformat(str(value))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{field} deve usar AAAA-MM-DD") from exc

    raw_start = request.args.get("date_from")
    raw_end = request.args.get("date_to")
    end_day = parse_day(raw_end, "date_to") if raw_end else today
    if raw_start:
        start_day = parse_day(raw_start, "date_from")
    elif period == "all":
        start_day = date(2000, 1, 1)
    else:
        days = presets.get(period, default_days)
        start_day = end_day - timedelta(days=days - 1)
    if start_day > end_day:
        raise ValueError("date_from não pode ser posterior a date_to")

    date_from_out = None if (period == "all" and not raw_start) else start_day.isoformat()
    return (
        datetime.combine(start_day, time.min),
        datetime.combine(end_day, time.max),
        date_from_out,
        end_day.isoformat(),
    )


def _parse_int_field(value, name, *, minimum=0, maximum=None):
    dec = parse_decimal(value, name, minimum=Decimal(str(minimum)))
    if dec != dec.to_integral_value():
        raise ValueError(f"{name} deve ser inteiro")
    result = int(dec)
    if maximum is not None and result > maximum:
        raise ValueError(f"{name} excede o máximo de {maximum}")
    return result


def _apply_pagination(query, *, default_limit=None, max_limit=200):
    raw_limit = request.args.get("limit")
    raw_offset = request.args.get("offset")
    if raw_limit is not None:
        try:
            limit = min(max(int(raw_limit), 1), max_limit)
        except (TypeError, ValueError):
            raise ValueError("limit inválido")
        query = query.limit(limit)
    elif default_limit is not None:
        query = query.limit(default_limit)
    if raw_offset is not None:
        try:
            offset = max(int(raw_offset), 0)
        except (TypeError, ValueError):
            raise ValueError("offset inválido")
        query = query.offset(offset)
    return query


# ═══════════════════════════════════════════════════════════════
# SERIALIZERS
# ═══════════════════════════════════════════════════════════════

def user_json(user):
    return {
        "id": user.id, "name": user.name, "email": user.email,
        "phone": user.phone, "role": user.role, "active": user.active,
    }


def delivery_json(delivery, *, expose_addresses=True):
    return {
        "id": delivery.id, "order_id": delivery.order_id,
        "driver": user_json(delivery.driver) if delivery.driver else None,
        "status": delivery.status,
        "pickup_address": delivery.pickup_address if expose_addresses else None,
        "delivery_address": delivery.delivery_address if expose_addresses else None,
        "delivery_fee": money(delivery.delivery_fee),
        "distance_km": (money(delivery.distance_km)
                        if delivery.distance_km is not None else None),
        "accepted_at": iso_utc(delivery.accepted_at),
        "picked_up_at": iso_utc(delivery.picked_up_at),
        "delivered_at": iso_utc(delivery.delivered_at),
        "cancelled_at": iso_utc(delivery.cancelled_at),
        "created_at": iso_utc(delivery.created_at),
    }


def store_json(store):
    return {
        "id": store.id,
        "name": store.name,
        "category": store.category.name if store.category else None,
        "category_id": store.category_id,
        "description": store.description,
        "image_url": store.image_url,
        "city": store.city,
        "state": store.state,
        "accepts_orders": store.accepts_orders,
        "accepts_appointments": store.accepts_appointments,
        "accepts_services": store.accepts_services,
        "delivery_fee": money(get_store_delivery_fee(store)),
        "plan_type": getattr(store, "plan_type", "standard"),
        "commission_rate": float(store.commission_rate) if store.commission_rate else 0.0,
        "delivery_commission_rate": (
            float(getattr(store, "delivery_commission_rate", 0) or 0)
            if getattr(store, "delivery_commission_rate", None) else 0.0
        ),
    }


def product_json(product):
    return {
        "id": product.id, "store_id": product.store_id,
        "store_name": product.store.name if product.store else None,
        "category_id": product.category_id, "name": product.name,
        "description": product.description, "sku": product.sku,
        "price": money(product.price), "stock": product.stock,
        "minimum_stock": product.minimum_stock,
        "stock_status": (
            "out" if product.stock <= 0
            else "low" if product.stock <= product.minimum_stock
            else "ok"
        ),
        "inventory_value": money(product.price * product.stock),
        "image_url": product.image_url,
    }


def stock_movement_json(movement):
    return {
        "id": movement.id, "product_id": movement.product_id,
        "product_name": movement.product.name if movement.product else None,
        "type": movement.type, "quantity": movement.quantity,
        "stock_before": movement.stock_before, "stock_after": movement.stock_after,
        "reason": movement.reason,
        "reference_type": movement.reference_type,
        "reference_id": movement.reference_id,
        "actor": user_json(movement.actor) if movement.actor else None,
        "created_at": iso_utc(movement.created_at),
    }


def transaction_json(tx):
    return {
        "id": tx.id, "order_id": tx.order_id, "type": tx.type,
        "amount": money(tx.amount), "beneficiary": tx.beneficiary,
        "beneficiary_id": tx.beneficiary_id, "status": tx.status,
        "settled_at": iso_utc(tx.settled_at), "created_at": iso_utc(tx.created_at),
    }


def _settle_block_reason(tx):
    """Regra única de liquidação manual (JSON can_settle e endpoint).

    Retorna o motivo do bloqueio ou None se pode liquidar. Regras lote 1:
    só pendente com valor; beneficiário identificado (platform é a própria
    casa); pedido pago e entregue/concluído; escrow respeitado; repasse já
    feito via split não liquida de novo; gate MANUAL_SETTLE só vale para
    pedidos de gateway (cash liquida manualmente).
    """
    order = tx.order
    if tx.status == TransactionStatus.SETTLED:
        return "já liquidada"
    if tx.status != TransactionStatus.PENDING:
        return "somente transações pendentes podem ser liquidadas"
    if not tx.amount or tx.amount <= 0:
        return "valor zero — nada a liquidar"
    if tx.beneficiary in {"store", "provider", "driver"} \
            and not tx.beneficiary_id:
        return "transação sem beneficiário identificado"
    if not order:
        return "transação sem pedido vinculado"
    if order.status == OrderStatus.CANCELLED:
        return "pedido cancelado"
    if order.payment_status != PaymentStatus.PAID:
        return "pedido ainda não foi pago pelo cliente"
    if order.status not in {OrderStatus.DELIVERED, OrderStatus.COMPLETED}:
        return "liquidação só após a entrega/conclusão do pedido"
    if (order.payment_release_at and order.payment_release_at > utcnow()
            and tx.beneficiary in {"store", "provider"}):
        return f"escrow ativo — libera em {iso_utc(order.payment_release_at)}"
    if tx.type == TransactionType.STORE_RECEIVABLE:
        # Split só repassou se a cobrança foi efetivamente paga: cobrança
        # cancelada numa troca de método não bloqueia a liquidação manual
        # do novo método (ex.: cartão com split → cash).
        split_paid_states = {"paid", "partially_refunded",
                             "paid_after_cancel_review"}
        pay = AsaasPayment.query.filter_by(order_id=order.id).first()
        if pay and pay.split_wallet_id and pay.state in split_paid_states:
            return "repasse já feito via split no gateway"
        link = AsaasCheckoutOrder.query.filter_by(order_id=order.id).first()
        if link:
            checkout = db.session.get(AsaasCheckoutPayment, link.checkout_id)
            if checkout and checkout.split_enabled \
                    and checkout.state in split_paid_states:
                return "repasse já feito via split no gateway"
    if (order.payment_method in GATEWAY_PAYMENT_METHODS
            and current_app.config.get("ASAAS_ENABLED")
            and not current_app.config.get("MANUAL_SETTLE_ALLOWED")):
        return ("liquidação manual indisponível para pedido de gateway: "
                "comprove transferência externa")
    return None


def admin_transaction_json(tx):
    base = transaction_json(tx)
    reason = _settle_block_reason(tx)
    base["can_settle"] = reason is None
    base["settle_blocked_reason"] = reason
    order = tx.order
    base["order_payment_status"] = _enum_value(order.payment_status) if order else None
    base["order_status"] = _enum_value(order.status) if order else None
    return base


def service_json(service):
    return {
        "id": service.id, "store_id": service.store_id,
        "store_name": service.store.name if service.store else None,
        "provider_id": service.provider_id,
        "provider_name": service.provider.name if service.provider else None,
        "category_id": service.category_id,
        "name": service.title, "title": service.title,
        "description": service.description, "image_url": service.image_url,
        "duration_minutes": service.duration_minutes,
        "price": money(service.price) if service.price is not None else None,
        "pricing_model": service.pricing_model,
        "hourly_rate": (money(service.hourly_rate)
                        if service.hourly_rate is not None else None),
        "min_hours": service.min_hours,
        "visit_fee": (money(service.visit_fee)
                      if service.visit_fee is not None else None),
        "modality": service.modality,
        "rating": float(service.rating_avg) if service.rating_avg is not None else 0.0,
        "active": service.active,
    }


def order_summary_json(order):
    return {
        "id": order.id, "code": order.code, "type": order.type,
        "status": order.status, "payment_status": order.payment_status,
        "payment_method": order.payment_method,
        "subtotal": money(order.subtotal),
        "delivery_fee": money(order.delivery_fee),
        "discount_amount": money(order.discount_amount),
        "total": money(order.total_amount),
        "refunded_amount": money(order.refunded_amount or 0),
        "address": order.address,
        "scheduled_for": iso_utc(order.scheduled_for),
        "created_at": iso_utc(order.created_at),
        "delivery": delivery_json(order.delivery) if order.delivery else None,
    }


def driver_profile_json(profile):
    return {
        "id": profile.id, "document": profile.document,
        "license_number": profile.license_number,
        "vehicle_type": profile.vehicle_type,
        "vehicle_plate": profile.vehicle_plate,
        "available": profile.available, "approved": profile.approved,
        "latitude": (float(profile.current_latitude)
                     if profile.current_latitude is not None else None),
        "longitude": (float(profile.current_longitude)
                      if profile.current_longitude is not None else None),
    }


def provider_profile_json(profile):
    return {
        "id": profile.id, "user_id": profile.user_id,
        "headline": profile.headline, "bio": profile.bio,
        "years_experience": profile.years_experience,
        "offers_remote": profile.offers_remote,
        "offers_in_person": profile.offers_in_person,
        "service_radius_km": (float(profile.service_radius_km)
                              if profile.service_radius_km is not None else 0.0),
        "city": profile.city, "state": profile.state,
        "verification_status": profile.verification_status,
        "is_available": profile.is_available,
        "rating": float(profile.rating_avg) if profile.rating_avg is not None else 0.0,
        "rating_count": profile.rating_count,
        "completed_jobs": profile.completed_jobs,
    }


def _empty_provider_profile(user_id):
    return {
        "id": None, "user_id": user_id, "headline": None, "bio": None,
        "years_experience": 0, "offers_remote": False, "offers_in_person": False,
        "service_radius_km": 0.0, "city": None, "state": None,
        "verification_status": "pending", "is_available": False,
        "rating": 0.0, "rating_count": 0, "completed_jobs": 0,
    }


# ═══════════════════════════════════════════════════════════════
# HELPERS DE DOMÍNIO
# ═══════════════════════════════════════════════════════════════

def adjust_stock(product, delta, movement_type, *, actor_id,
                 reason=None, reference_type=None, reference_id=None):
    before = product.stock
    after = before + delta
    if after < 0:
        raise ValueError("estoque não pode ficar negativo")
    product.stock = after
    db.session.add(StockMovement(
        product_id=product.id, actor_id=actor_id, type=movement_type,
        quantity=delta, stock_before=before, stock_after=after,
        reason=reason, reference_type=reference_type, reference_id=reference_id,
    ))


def get_or_create_cart(user_id: int):
    cart = Cart.query.filter_by(customer_id=user_id).first()
    if cart:
        return cart
    cart = Cart(customer_id=user_id)
    db.session.add(cart)
    try:
        db.session.flush()
    except IntegrityError:
        db.session.rollback()
        cart = Cart.query.filter_by(customer_id=user_id).first()
        if not cart:
            raise
    return cart


def cart_json(cart):
    rows = (
        CartItem.query
        .filter_by(cart_id=cart.id)
        .options(
            joinedload(CartItem.product).joinedload(Product.store),
            joinedload(CartItem.service).joinedload(Service.store),
        )
        .all()
    )
    subtotal = Decimal("0")
    items = []
    stores = {}
    for item in rows:
        subject = item.product or item.service
        if not subject or not subject.active or subject.price is None:
            continue
        line = subject.price * item.quantity
        subtotal += line
        store = subject.store
        if store:
            group = stores.setdefault(store.id, {
                "store_id": store.id, "store_name": store.name,
                "subtotal": Decimal("0"),
                "delivery_fee": Decimal("0.00"),
            })
            if item.product:
                group["delivery_fee"] = get_store_delivery_fee(store)
            group["subtotal"] += line
        items.append({
            "id": item.id, "product_id": item.product_id,
            "service_id": item.service_id,
            "type": "product" if item.product_id else "service",
            "store_id": subject.store_id,
            "name": item.product.name if item.product else item.service.title,
            "store_name": store.name if store else None,
            "quantity": item.quantity,
            "unit_price": money(subject.price),
            "line_total": money(line),
            "image_url": subject.image_url,
        })
    delivery_total = sum((g["delivery_fee"] for g in stores.values()), Decimal("0"))
    return {
        "id": cart.id, "items": items,
        "stores": [
            {"store_id": g["store_id"], "store_name": g["store_name"],
             "subtotal": money(g["subtotal"]),
             "delivery_fee": money(g["delivery_fee"])}
            for g in stores.values()
        ],
        "subtotal": money(subtotal),
        "delivery_fee": money(delivery_total),
        "total": money(subtotal + delivery_total),
        "item_count": sum(x["quantity"] for x in items),
    }


def owned_store(store_id):
    store = db.session.get(Store, store_id)
    if not store:
        return None, (jsonify({"error": "loja não encontrada"}), 404)
    if g.current_user.role != UserRole.ADMIN and store.owner_id != g.current_user.id:
        return None, (jsonify({"error": "acesso negado"}), 403)
    return store, None


def _new_order_code():
    return f"SW{uuid4().hex[:20].upper()}"


def _create_tokens_with_family(user, *, family_id=None, commit=False):
    return create_tokens(user, commit=commit, family_id=family_id)


def _ensure_appointment_order(appointment):
    if appointment.order_id and appointment.order:
        return appointment.order

    service = appointment.service
    price = (service.price or Decimal("0")).quantize(Decimal("0.01"))
    visit_fee = (service.visit_fee or Decimal("0")).quantize(Decimal("0.01"))
    total = (price + visit_fee).quantize(Decimal("0.01"))

    commission_rate = Decimal("0")
    if service.store and service.store.commission_rate:
        commission_rate = service.store.commission_rate
    commission = (price * commission_rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    order = Order(
        code=_new_order_code(),
        customer_id=appointment.customer_id,
        type=OrderType.SERVICE,
        provider_id=appointment.provider_id,
        status=OrderStatus.SCHEDULED,
        payment_status=PaymentStatus.PENDING,
        payment_method=PaymentMethod.CASH,
        subtotal=price,
        visit_fee=visit_fee,
        total_amount=total,
        commission_value=commission,
        scheduled_for=appointment.scheduled_at,
        address=None,
        notes=appointment.notes,
    )
    db.session.add(order)
    db.session.flush()
    appointment.order_id = order.id
    return order


def _complete_appointment(appointment, actor_id):
    """Conclui agendamento + pedido de serviço + ledger, idempotente.

    Retorna True se concluiu agora. Erros propagam (nada de except: pass
    engolindo scheduled→completed e deixando o prestador sem receber).
    """
    order = _ensure_appointment_order(appointment)
    if order.status == OrderStatus.COMPLETED:
        return False
    _apply_order_transition(order, OrderStatus.COMPLETED, actor_id=actor_id)
    order.payment_status = PaymentStatus.PAID
    if not order.transactions:
        db.session.add_all([
            Transaction(order_id=order.id, type=TransactionType.COMMISSION,
                        amount=order.commission_value, beneficiary="platform",
                        status=TransactionStatus.PENDING),
            Transaction(order_id=order.id,
                        type=TransactionType.PROVIDER_RECEIVABLE,
                        amount=order.total_amount - order.commission_value,
                        beneficiary="provider",
                        beneficiary_id=appointment.provider_id,
                        status=TransactionStatus.PENDING),
        ])
    provider = db.session.get(User, appointment.provider_id)
    if provider and provider.provider_profile:
        provider.provider_profile.completed_jobs = (
            provider.provider_profile.completed_jobs or 0) + 1
    return True


def _cancel_appointment_order(appointment, reason, actor_id):
    if appointment.order:
        _apply_order_transition(appointment.order, OrderStatus.CANCELLED,
                                reason=reason, actor_id=actor_id)


def _enum_value(value):
    if value is None:
        return None
    if hasattr(value, "value"):
        return str(value.value).lower()
    return str(value).lower()


def _coerce_enum(enum_cls, value):
    if value is None:
        return None
    target = _enum_value(value)

    members = getattr(enum_cls, "__members__", None)
    if members:
        for member in members.values():
            if _enum_value(member) == target:
                return member.value
        return value

    for name in dir(enum_cls):
        if name.startswith("_"):
            continue
        attr = getattr(enum_cls, name)
        if isinstance(attr, str) and attr.lower() == target:
            return attr
    return value


def _apply_order_transition(order, new_status, *, reason=None, actor_id=None):
    status_value = _coerce_enum(OrderStatus, new_status)

    known = {
        getattr(OrderStatus, name) for name in dir(OrderStatus)
        if name.isupper() and isinstance(getattr(OrderStatus, name), str)
    }
    if status_value not in known:
        raise ValueError(f"status inválido: {new_status!r}")

    if not order.can_transition_to(status_value):
        raise ValueError("transição de status inválida")
    if status_value == order.status:
        return

    if (status_value in {
                OrderStatus.CONFIRMED, OrderStatus.PREPARING,
                OrderStatus.READY, OrderStatus.PICKED_UP,
                OrderStatus.OUT_FOR_DELIVERY, OrderStatus.DELIVERED,
            }
            and order.payment_method in GATEWAY_PAYMENT_METHODS
            and order.payment_status != PaymentStatus.PAID):
        raise ValueError(
            "pedido precisa estar pago antes de avançar para este status"
        )

    if status_value == OrderStatus.CANCELLED:
        # Cancelamento central (lote 1): estoque/cupom 1x, cobrança viva
        # marcada cancelada; DELETE no gateway é do caller pós-commit
        # quando ele coleta as cobranças (merchant/cliente).
        from ..operations import cancel_order_central
        cancel_order_central(order, reason or "Cancelamento", actor_id)
        if actor_id:
            db.session.add(AuditLog(
                actor_id=actor_id, action="order.transition",
                entity="order", entity_id=order.id,
                diff={"to": "cancelled", "reason": reason},
                ip=request.remote_addr))
        return

    now = utcnow()
    order.status = status_value

    if status_value == OrderStatus.READY:
        order.ready_at = now
    elif status_value == OrderStatus.PICKED_UP:
        order.picked_up_at = now
    elif status_value == OrderStatus.OUT_FOR_DELIVERY:
        order.picked_up_at = order.picked_up_at or now
    elif status_value == OrderStatus.DELIVERED:
        order.delivered_at = now
        release_days = current_app.config.get(
            "PAYMENT_RELEASE_DAYS", DEFAULT_PAYMENT_RELEASE_DAYS
        )
        order.payment_release_at = now + timedelta(days=int(release_days))
    elif status_value == OrderStatus.IN_PROGRESS:
        order.started_at = now
    elif status_value == OrderStatus.COMPLETED:
        order.completed_at = now
    if actor_id:
        db.session.add(AuditLog(
            actor_id=actor_id, action="order.transition",
            entity="order", entity_id=order.id,
            diff={"to": _enum_value(status_value), "reason": reason},
            ip=request.remote_addr,
        ))


def order_next_statuses(order):
    if order.status in {OrderStatus.DELIVERED, OrderStatus.CANCELLED, OrderStatus.COMPLETED}:
        return []

    candidates = [
        OrderStatus.CONFIRMED, OrderStatus.PREPARING, OrderStatus.READY,
        OrderStatus.PICKED_UP, OrderStatus.OUT_FOR_DELIVERY, OrderStatus.DELIVERED,
        OrderStatus.IN_PROGRESS, OrderStatus.COMPLETED, OrderStatus.CANCELLED,
    ]
    payment_blocked = {
        OrderStatus.CONFIRMED, OrderStatus.PREPARING, OrderStatus.READY,
        OrderStatus.PICKED_UP, OrderStatus.OUT_FOR_DELIVERY, OrderStatus.DELIVERED,
    }
    gateway_needs_payment = (
        current_app.config.get("ASAAS_ENABLED")
        and order.payment_method in GATEWAY_PAYMENT_METHODS
        and order.payment_status != PaymentStatus.PAID
    )

    result = []
    for c in candidates:
        if c == order.status:
            continue
        if not order.can_transition_to(c):
            continue
        if gateway_needs_payment and c in payment_blocked:
            continue
        result.append(_enum_value(c))
    return result


# ═══════════════════════════════════════════════════════════════
# CUPOM HELPERS
# ═══════════════════════════════════════════════════════════════

def _validate_coupon(code, user_id, subtotal, context="products"):
    """Valida e retorna (coupon, discount_total). Lança ValueError se inválido.

    ``subtotal`` é o subtotal ELEGÍVEL e ``context`` o escopo da compra
    ("products" no checkout de produtos): cupom de serviços não desconta
    produto e vice-versa (applies_to, lote 2).
    """
    if not code:
        return None, Decimal("0.00")

    coupon = db.session.query(Coupon).filter_by(
        code=str(code).strip().upper()
    ).with_for_update().first()

    if not coupon or not coupon.is_valid_now():
        raise ValueError("Cupom inválido ou expirado.")

    if coupon.applies_to not in (CouponAppliesTo.ALL, context):
        raise ValueError(
            "Este cupom é válido apenas para "
            + ("serviços." if coupon.applies_to == CouponAppliesTo.SERVICES
               else "produtos."))

    if subtotal < coupon.min_order_value:
        raise ValueError(f"O valor mínimo para este cupom é R$ {coupon.min_order_value:.2f}.")

    user_uses = (
        db.session.query(CouponRedemption.checkout_ref)
        .join(Order, CouponRedemption.order_id == Order.id)
        .filter(CouponRedemption.coupon_id == coupon.id,
                CouponRedemption.user_id == user_id,
                Order.status != OrderStatus.CANCELLED)
        .distinct().count()
    )

    if user_uses >= coupon.per_user_limit:
        raise ValueError("Você já atingiu o limite de uso deste cupom.")

    discount_total = coupon.calculate_discount(subtotal)
    if discount_total <= 0:
        raise ValueError("O cupom não gerou desconto para este pedido.")

    return coupon, discount_total


# ═══════════════════════════════════════════════════════════════
# HEALTH / CONFIG
# ═══════════════════════════════════════════════════════════════

@api_bp.get("/health")
def api_health():
    # RENDER_GIT_COMMIT é injetado pelo Render; expõe o commit deployado
    # para diagnosticar deploy defasado sem abrir o painel.
    return jsonify({
        "status": "ok",
        "service": "syncroway-api",
        "commit": os.environ.get("RENDER_GIT_COMMIT"),
    })


@api_bp.get("/public-config")
def public_config():
    asaas_enabled = bool(current_app.config.get("ASAAS_ENABLED"))
    methods = [PaymentMethod.CASH]
    if asaas_enabled:
        methods += [PaymentMethod.PIX, PaymentMethod.CARD_ONLINE]
    response = jsonify({
        "asaas_enabled": asaas_enabled,
        "payment_methods": methods,
        "api_prefix": current_app.config.get("API_PREFIX", "/api"),
        "delivery_fee_per_store": str(current_app.config.get("DELIVERY_FEE_PER_STORE", "0")),
    })
    response.headers["Cache-Control"] = "public, max-age=300"
    return response


# ═══════════════════════════════════════════════════════════════
# AUTH
# ═══════════════════════════════════════════════════════════════

@api_bp.post("/auth/register")
def register():
    data = request.get_json(silent=True) or {}
    if not all(str(data.get(k, "")).strip() for k in ("name", "email", "password")):
        return jsonify({"error": "name, email e password são obrigatórios"}), 400
    email = data["email"].strip().lower()
    if len(str(data["password"])) < 8:
        return jsonify({"error": "password deve possuir ao menos 8 caracteres"}), 400

    user = User(
        name=data["name"].strip(), email=email,
        password_hash=generate_password_hash(data["password"]),
        phone=data.get("phone"), role=UserRole.CUSTOMER,
    )
    db.session.add(user)
    try:
        db.session.flush()
        db.session.add(Cart(customer_id=user.id))
        tokens = _create_tokens_with_family(
            user, family_id=str(uuid4()), commit=False,
        )
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return jsonify({"error": "e-mail já cadastrado"}), 409
    return jsonify({"user": user_json(user), **tokens}), 201


@api_bp.post("/auth/login")
@limiter.limit("10 per minute")
def login():
    data = request.get_json(silent=True) or {}
    email = str(data.get("email", "")).strip().lower()
    password = str(data.get("password", ""))
    user = User.query.filter_by(email=email).first()
    if (not user or not user.active or user.is_deleted
            or not user.check_password(password)):
        return jsonify({"error": "e-mail ou senha inválidos"}), 401
    user.last_login_at = utcnow()
    tokens = _create_tokens_with_family(
        user, family_id=str(uuid4()), commit=False,
    )
    db.session.commit()
    return jsonify({"user": user_json(user), **tokens})


@api_bp.post("/auth/refresh")
def refresh_token():
    data = request.get_json(silent=True) or {}
    token_str = (data.get("refresh_token") or "").strip()
    if not token_str:
        return jsonify({"error": "refresh_token é obrigatório"}), 400

    payload = _decode_token(token_str, expected_type="refresh")
    if not payload:
        return jsonify({"error": "token inválido ou expirado"}), 401
    try:
        user_id = int(payload["sub"])
    except (KeyError, TypeError, ValueError):
        return jsonify({"error": "token inválido"}), 401

    db_token = (
        RefreshToken.query
        .filter_by(token=hash_refresh_token(token_str))
        .with_for_update()
        .first()
    )
    if not db_token or db_token.user_id != user_id:
        return jsonify({"error": "token revogado ou não encontrado"}), 401
    if db_token.expires_at and db_token.expires_at < utcnow():
        db_token.revoked = True
        db.session.commit()
        return jsonify({"error": "token expirado"}), 401
    if db_token.revoked:
        # Reuso de token já rotacionado: derruba a família inteira.
        revoke_token_family(db_token.family_id)
        db.session.commit()
        return jsonify({"error": "token revogado"}), 401

    user = db.session.get(User, user_id)
    if not user or not user.active or user.is_deleted:
        return jsonify({"error": "usuário inválido"}), 401

    db_token.revoked = True
    tokens = create_tokens(user, commit=True, family_id=db_token.family_id)
    return jsonify(tokens)


@api_bp.post("/auth/logout")
@require_auth
def logout():
    data = request.get_json(silent=True) or {}
    token_str = data.get("refresh_token")
    if token_str:
        db_token = RefreshToken.query.filter_by(
            token=hash_refresh_token(token_str), user_id=g.current_user.id,
        ).first()
        if db_token:
            db_token.revoked = True
            db.session.commit()
    return jsonify({"message": "Logout realizado com sucesso"}), 200


@api_bp.get("/me")
@require_auth
def me():
    return jsonify(user_json(g.current_user))


@api_bp.post("/auth/change-password")
@require_auth
def change_password():
    """Troca a senha e revoga todas as sessões (refresh) do usuário."""
    data = request.get_json(silent=True) or {}
    current = str(data.get("current_password") or "")
    new = str(data.get("new_password") or "")
    if not g.current_user.check_password(current):
        return jsonify({"error": "senha atual inválida"}), 401
    if len(new) < 8:
        return jsonify({
            "error": "new_password deve possuir ao menos 8 caracteres"}), 400
    g.current_user.password_hash = generate_password_hash(new)
    revoke_user_sessions(g.current_user.id)
    db.session.commit()
    return jsonify({"message": "senha alterada; faça login novamente"})


# ═══════════════════════════════════════════════════════════════
# CUPONS
# ═══════════════════════════════════════════════════════════════

@api_bp.post("/coupons/validate")
@require_roles(UserRole.CUSTOMER)
def validate_coupon():
    data = request.get_json(silent=True) or {}
    code = str(data.get("code", "")).strip().upper()
    if not code:
        return jsonify({"error": "Informe o código do cupom."}), 400

    cart = get_or_create_cart(g.current_user.id)
    cart_data = cart_json(cart)
    subtotal = Decimal(str(cart_data["subtotal"]))
    # Escopo: desconto só sobre itens elegíveis do carrinho.
    product_subtotal = sum(
        (Decimal(str(i["line_total"])) for i in cart_data["items"]
         if i["type"] == "product"), Decimal("0"))
    service_subtotal = subtotal - product_subtotal

    try:
        # Contexto pelo conteúdo: carrinho só de serviços aceita cupom
        # de serviços; misto/produtos segue o checkout de produtos.
        context = "services" if service_subtotal > 0 \
            and product_subtotal == 0 else "products"
        eligible = service_subtotal if context == "services" \
            else product_subtotal
        coupon, discount_total = _validate_coupon(
            code, g.current_user.id, eligible, context=context)
        return jsonify({
            "code": coupon.code,
            "description": coupon.description,
            "discount_amount": money(discount_total),
            "subtotal_with_discount": money(subtotal - discount_total)
        })
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


# ═══════════════════════════════════════════════════════════════
# CATALOG (público)
# ═══════════════════════════════════════════════════════════════

@api_bp.get("/categories")
def categories():
    rows = Category.query.filter_by(active=True).order_by(Category.name).all()
    return jsonify([
        {"id": c.id, "name": c.name, "slug": c.slug, "kind": c.kind, "icon": c.icon}
        for c in rows
    ])


@api_bp.get("/stores")
def stores():
    query = request.args.get("q", "").strip()
    category_id = request.args.get("category_id", type=int)
    stmt = Store.query.filter_by(active=True)
    if category_id:
        stmt = stmt.filter(Store.category_id == category_id)
    if query:
        like = f"%{query}%"
        stmt = stmt.filter(or_(Store.name.ilike(like),
                               Store.description.ilike(like)))
    try:
        stmt = _apply_pagination(stmt.order_by(Store.name.asc()))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify([store_json(x) for x in stmt.all()])


@api_bp.get("/stores/<int:store_id>")
def store_detail(store_id):
    store = Store.query.filter_by(id=store_id, active=True).first_or_404()
    products = Product.query.filter_by(store_id=store.id, active=True).all()
    services = Service.query.filter_by(store_id=store.id, active=True).all()
    return jsonify({
        **store_json(store),
        "products": [product_json(p) for p in products],
        "services": [service_json(s) for s in services],
    })


@api_bp.get("/products")
def products():
    query = request.args.get("q", "").strip()
    store_id = request.args.get("store_id", type=int)
    category_id = request.args.get("category_id", type=int)
    stmt = Product.query.filter_by(active=True).join(
        Store, Product.store_id == Store.id
    ).filter(Store.active.is_(True))
    if store_id:
        stmt = stmt.filter(Product.store_id == store_id)
    if category_id:
        stmt = stmt.filter(Product.category_id == category_id)
    if query:
        like = f"%{query}%"
        stmt = stmt.filter(or_(Product.name.ilike(like),
                               Product.description.ilike(like)))
    try:
        stmt = _apply_pagination(stmt.order_by(Product.name))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify([product_json(x) for x in stmt.all()])


@api_bp.get("/products/<int:product_id>")
def product_detail(product_id):
    product = (
        Product.query
        .filter(Product.id == product_id, Product.active.is_(True))
        .join(Store, Product.store_id == Store.id)
        .filter(Store.active.is_(True))
        .first()
    )
    if not product:
        return jsonify({"error": "produto não encontrado"}), 404
    return jsonify(product_json(product))


@api_bp.get("/services/<int:service_id>")
def service_detail(service_id):
    service = (
        Service.query
        .filter(Service.id == service_id, Service.active.is_(True))
        .outerjoin(Store, Service.store_id == Store.id)
        .join(User, Service.provider_id == User.id)
        .filter(
            User.active.is_(True),
            or_(Service.store_id.is_(None), Store.active.is_(True)),
        )
        .first()
    )
    if not service:
        return jsonify({"error": "serviço não encontrado"}), 404
    return jsonify(service_json(service))


@api_bp.get("/services")
def services():
    query = request.args.get("q", "").strip()
    store_id = request.args.get("store_id", type=int)
    category_id = request.args.get("category_id", type=int)
    stmt = Service.query.filter(Service.active.is_(True)).outerjoin(
        Store, Service.store_id == Store.id
    ).join(User, Service.provider_id == User.id).filter(
        User.active.is_(True),
        or_(Service.store_id.is_(None), Store.active.is_(True)),
    )
    if store_id:
        stmt = stmt.filter(Service.store_id == store_id)
    if category_id:
        stmt = stmt.filter(Service.category_id == category_id)
    if query:
        like = f"%{query}%"
        stmt = stmt.filter(or_(Service.title.ilike(like),
                               Service.description.ilike(like)))
    try:
        stmt = _apply_pagination(stmt.order_by(Service.title))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify([service_json(x) for x in stmt.all()])


@api_bp.get("/catalog")
def catalog():
    item_type = request.args.get("type", "").strip().lower()
    query = request.args.get("q", "").strip()
    category_value = request.args.get("category", "").strip()

    category = None
    if category_value:
        aliases = {
            "veterinaria": "veterinaria-pet", "casa": "casa-manutencao",
            "moda": "moda", "beleza": "beleza",
        }
        slug = aliases.get(category_value, category_value)
        category = Category.query.filter_by(slug=slug, active=True).first()
        if not category:
            return jsonify({"items": [], "total": 0})

    items = []
    if item_type in {"", "product"}:
        stmt = Product.query.filter(Product.active.is_(True)).join(Store).filter(
            Store.active.is_(True)
        )
        if category:
            stmt = stmt.filter(Product.category_id == category.id)
        if query:
            like = f"%{query}%"
            stmt = stmt.filter(or_(Product.name.ilike(like),
                                   Product.description.ilike(like)))
        for product in stmt.order_by(Product.name).all():
            items.append({
                **product_json(product), "type": "product",
                "category": (getattr(product.category, "slug", None)
                             if product.category else None),
                "store": product.store.name, "rating": 0,
                "eta": "Consulte a entrega", "badge": "Disponível",
                "emoji": "🛍️", "art": "product",
            })

    if item_type in {"", "service"}:
        stmt = Service.query.filter(Service.active.is_(True)).outerjoin(
            Store, Service.store_id == Store.id
        ).join(User, Service.provider_id == User.id).filter(
            User.active.is_(True),
            or_(Service.store_id.is_(None), Store.active.is_(True)),
        )
        if category:
            stmt = stmt.filter(Service.category_id == category.id)
        if query:
            like = f"%{query}%"
            stmt = stmt.filter(or_(Service.title.ilike(like),
                                   Service.description.ilike(like)))
        for service in stmt.order_by(Service.title).all():
            data = service_json(service)
            items.append({
                **data, "type": "service",
                "category": (getattr(service.category, "slug", None)
                             if service.category else None),
                "store": data["store_name"] or data["provider_name"],
                "rating": data["rating"], "eta": "Consulte a agenda",
                "badge": "Agendável", "emoji": "🛠️", "art": "service",
            })

    return jsonify({"items": items, "total": len(items)})


# ═══════════════════════════════════════════════════════════════
# CART
# ═══════════════════════════════════════════════════════════════

@api_bp.get("/cart")
@require_roles(UserRole.CUSTOMER)
def get_cart():
    return jsonify(cart_json(get_or_create_cart(g.current_user.id)))


@api_bp.post("/cart/items")
@require_roles(UserRole.CUSTOMER)
def add_cart_item():
    data = request.get_json(silent=True) or {}
    try:
        product_id = _parse_int_field(data.get("product_id"), "product_id", minimum=1)
        quantity = _parse_int_field(data.get("quantity", 1), "quantity", minimum=1)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    product = (db.session.query(Product)
               .filter_by(id=product_id).with_for_update().first())
    if (not product or not product.active or not product.store
            or not product.store.active or not product.store.accepts_orders
            or product.stock < quantity):
        db.session.rollback()
        return jsonify({"error": "produto indisponível ou estoque insuficiente"}), 409

    cart = get_or_create_cart(g.current_user.id)

    # Carrinho multiloja: o checkout gera um pedido independente por loja.
    item = (CartItem.query
            .filter_by(cart_id=cart.id, product_id=product.id)
            .with_for_update().first())
    if item:
        if item.quantity + quantity > product.stock:
            db.session.rollback()
            return jsonify({"error": "estoque insuficiente"}), 409
        item.quantity += quantity
    else:
        db.session.add(CartItem(cart_id=cart.id, product_id=product.id,
                                quantity=quantity))
    db.session.commit()
    return jsonify(cart_json(cart)), 201


@api_bp.patch("/cart/items/<int:item_id>")
@require_roles(UserRole.CUSTOMER)
def update_cart_item(item_id):
    item = db.get_or_404(CartItem, item_id)
    if item.cart.customer_id != g.current_user.id:
        return jsonify({"error": "item não pertence ao usuário"}), 403
    data = request.get_json(silent=True) or {}
    try:
        quantity = int(data.get("quantity", 0))
    except (TypeError, ValueError):
        return jsonify({"error": "quantity deve ser inteiro"}), 400
    if quantity <= 0:
        db.session.delete(item)
    else:
        if not item.product or quantity > item.product.stock:
            return jsonify({"error": "estoque insuficiente"}), 409
        item.quantity = quantity
    db.session.commit()
    return jsonify(cart_json(item.cart))


@api_bp.delete("/cart/items/<int:item_id>")
@require_roles(UserRole.CUSTOMER)
def delete_cart_item(item_id):
    item = db.get_or_404(CartItem, item_id)
    if item.cart.customer_id != g.current_user.id:
        return jsonify({"error": "item não pertence ao usuário"}), 403
    cart = item.cart
    db.session.delete(item)
    db.session.commit()
    return jsonify(cart_json(cart))


# ═══════════════════════════════════════════════════════════════
# CHECKOUT
# ═══════════════════════════════════════════════════════════════

@api_bp.post("/checkout")
@require_roles(UserRole.CUSTOMER)
def checkout():
    data = request.get_json(silent=True) or {}
    address = str(data.get("address", "")).strip()
    payment_method = str(data.get("payment_method") or PaymentMethod.CASH).strip().lower()
    notes = str(data.get("notes") or "").strip() or None
    coupon_code = str(data.get("coupon_code") or "").strip().upper()

    if not address:
        return jsonify({"error": "endereço é obrigatório"}), 400
    if notes and len(notes) > MAX_NOTES_LENGTH:
        return jsonify({"error": f"notes excede {MAX_NOTES_LENGTH} caracteres"}), 400
    if payment_method not in VALID_PAYMENT_METHODS:
        return jsonify({"error": "forma de pagamento inválida"}), 400
    # Compatibilidade controlada para ambientes que explicitamente habilitam
    # frete informado pelo cliente; em produção o valor permanece server-owned.
    client_delivery_fee = None
    client_delivery_fees = {}
    try:
        if "delivery_fee" in data:
            client_delivery_fee = parse_decimal(
                data["delivery_fee"], "delivery_fee",
                minimum=Decimal("0"), maximum=MAX_STORE_DELIVERY_FEE, places=2,
            )
        raw_fees = data.get("delivery_fees")
        if raw_fees is not None:
            if not isinstance(raw_fees, dict):
                raise ValueError("delivery_fees deve ser um objeto")
            for raw_store_id, raw_fee in raw_fees.items():
                if not str(raw_store_id).isdigit():
                    raise ValueError("delivery_fees contém um store_id inválido")
                client_delivery_fees[int(raw_store_id)] = parse_decimal(
                    raw_fee, "delivery_fees",
                    minimum=Decimal("0"), maximum=MAX_STORE_DELIVERY_FEE, places=2,
                )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    if payment_method in GATEWAY_PAYMENT_METHODS and not current_app.config.get("ASAAS_ENABLED"):
        return jsonify({"error": "pagamento online indisponível"}), 409

    cart = get_or_create_cart(g.current_user.id)
    cart_items = (CartItem.query.filter_by(cart_id=cart.id)
                  .with_for_update().all())
    if not cart_items:
        db.session.rollback()
        return jsonify({"error": "carrinho vazio"}), 400
    if any(item.service_id for item in cart_items):
        db.session.rollback()
        return jsonify({
            "error": "serviços devem ser contratados pelo fluxo de agendamento"
        }), 409

    product_ids = sorted({item.product_id for item in cart_items if item.product_id})
    try:
        locked_products = db.session.query(Product).filter(
            Product.id.in_(product_ids)
        ).order_by(Product.id).with_for_update().all()
        products_map = {p.id: p for p in locked_products}

        items_by_store = {}
        total_subtotal = Decimal("0")

        for item in cart_items:
            product = products_map.get(item.product_id)
            if (not product or not product.active or not product.store
                    or not product.store.active or not product.store.accepts_orders
                    or product.stock < item.quantity):
                db.session.rollback()
                product_name = product.name if product else f"ID {item.product_id}"
                return jsonify({
                    "error": f"Produto indisponível ou estoque insuficiente: {product_name}"
                }), 409
            items_by_store.setdefault(product.store_id, []).append((item, product))
            total_subtotal += product.price * item.quantity

        coupon = None
        total_discount = Decimal("0.00")
        checkout_ref = str(uuid4())

        if coupon_code:
            try:
                coupon, total_discount = _validate_coupon(coupon_code, g.current_user.id, total_subtotal)
            except ValueError as exc:
                db.session.rollback()
                return jsonify({"error": str(exc)}), 400

        discounts_by_store = {}
        if total_discount > 0:
            # Rateio exato em centavos (maior resto, ROUND_HALF_UP na
            # base): soma == total_discount e nenhuma loja negativa.
            from ..refunds import _allocate
            store_ids = list(items_by_store.keys())
            store_subtotals = [
                sum(p.price * item.quantity
                    for item, p in items_by_store[sid])
                for sid in store_ids]
            for sid, share, sub in zip(
                    store_ids,
                    _allocate(total_discount, store_subtotals),
                    store_subtotals):
                discounts_by_store[sid] = min(share, sub)

        if payment_method == PaymentMethod.CARD_ONLINE:
            # Mínimo R$ 20/pedido já no checkout (lote 2), antes de criar
            # pedido/reservar estoque: total por loja com desconto+frete.
            from ..payments import CARD_MINIMUM_AMOUNT, _brl
            below = []
            for sid, grouped in items_by_store.items():
                store = grouped[0][1].store
                store_sub = sum(p.price * item.quantity
                                for item, p in grouped)
                fee = (client_delivery_fees.get(
                    sid, client_delivery_fee
                    if client_delivery_fee is not None
                    else get_store_delivery_fee(store))
                    if current_app.config.get("DELIVERY_FEE_FROM_CLIENT")
                    else get_store_delivery_fee(store))
                total_store = (store_sub
                               - discounts_by_store.get(sid, Decimal("0"))
                               + fee).quantize(Decimal("0.01"),
                                               rounding=ROUND_HALF_UP)
                if total_store < CARD_MINIMUM_AMOUNT:
                    below.append({
                        "store_id": sid, "store_name": store.name,
                        "amount": str(total_store),
                        "missing_amount": str(
                            CARD_MINIMUM_AMOUNT - total_store)})
            if below:
                db.session.rollback()
                details = "; ".join(
                    f"o pedido da loja {b['store_name']} está em "
                    f"{_brl(Decimal(b['amount']))} (faltam "
                    f"{_brl(Decimal(b['missing_amount']))})" for b in below)
                return jsonify({
                    "error": (
                        f"O cartão online exige valor mínimo de "
                        f"{_brl(CARD_MINIMUM_AMOUNT)} por pedido, pois é "
                        f"gerada uma cobrança por loja: {details}. "
                        "Adicione itens dessa loja ou pague com Pix."),
                    "code": "card_minimum_not_met",
                    "minimum_amount": str(CARD_MINIMUM_AMOUNT),
                    "orders": below}), 422

        created_orders = []
        aggregate_subtotal = Decimal("0")
        aggregate_delivery_fee = Decimal("0")
        aggregate_discount = Decimal("0")

        for store_id, grouped_items in items_by_store.items():
            store = grouped_items[0][1].store
            store_delivery_fee = (
                client_delivery_fees.get(
                    store_id,
                    client_delivery_fee if client_delivery_fee is not None
                    else get_store_delivery_fee(store),
                )
                if current_app.config.get("DELIVERY_FEE_FROM_CLIENT")
                else get_store_delivery_fee(store)
            )
            store_discount = discounts_by_store.get(store_id, Decimal("0.00"))

            order = Order(
                code=_new_order_code(),
                customer_id=g.current_user.id,
                type=OrderType.PRODUCT,
                status=OrderStatus.PENDING,
                payment_status=PaymentStatus.PENDING,
                payment_method=payment_method,
                checkout_ref=checkout_ref,
                delivery_fee=store_delivery_fee,
                discount_amount=store_discount,
                coupon_id=coupon.id if coupon else None,
                address=address,
                notes=notes,
            )
            db.session.add(order)
            db.session.flush()

            if coupon and store_discount > 0:
                db.session.add(CouponRedemption(
                    coupon_id=coupon.id,
                    user_id=g.current_user.id,
                    order_id=order.id,
                    checkout_ref=checkout_ref,
                    discount_amount=store_discount
                ))

            subtotal = Decimal("0")
            for item, product in grouped_items:
                line_total = product.price * item.quantity
                subtotal += line_total

                order.items.append(OrderItem(
                    product_id=product.id, item_name=product.name,
                    item_type="product", quantity=item.quantity,
                    unit_price=product.price, total_price=line_total,
                ))
                adjust_stock(
                    product, -item.quantity, StockMovementType.SALE,
                    actor_id=None,
                    reason=f"Venda do pedido {order.code}",
                    reference_type="order", reference_id=order.id,
                )
                db.session.delete(item)

            final_subtotal = subtotal - store_discount
            if final_subtotal < 0:
                final_subtotal = Decimal("0.00")

            commission_total = (final_subtotal * Decimal("0.12")).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )

            order.subtotal = final_subtotal.quantize(Decimal("0.01"))
            order.total_amount = (final_subtotal + store_delivery_fee).quantize(Decimal("0.01"))
            order.commission_value = commission_total

            db.session.add(Delivery(
                order_id=order.id, status=DeliveryStatus.AWAITING_DRIVER,
                pickup_address=store.address, delivery_address=address,
                delivery_fee=store_delivery_fee,
            ))
            db.session.add_all([
                Transaction(order_id=order.id, type=TransactionType.COMMISSION,
                            amount=order.commission_value, beneficiary="platform",
                            status=TransactionStatus.PENDING),
                Transaction(order_id=order.id, type=TransactionType.STORE_RECEIVABLE,
                            amount=final_subtotal - order.commission_value,
                            beneficiary="store", beneficiary_id=store.owner_id,
                            status=TransactionStatus.PENDING),
                Transaction(order_id=order.id, type=TransactionType.DELIVERY_FEE,
                            amount=store_delivery_fee, beneficiary="driver",
                            status=TransactionStatus.PENDING),
            ])
            created_orders.append(order)

            aggregate_subtotal += final_subtotal
            aggregate_delivery_fee += store_delivery_fee
            aggregate_discount += store_discount

        if coupon:
            coupon.used_count += 1

        db.session.commit()

        orders_payload = [order_summary_json(o) for o in created_orders]
        response = {
            "orders": orders_payload, "order_count": len(orders_payload),
            "subtotal": float(aggregate_subtotal),
            "delivery_fee": float(aggregate_delivery_fee),
            "discount": float(aggregate_discount),
            "total": float(aggregate_subtotal + aggregate_delivery_fee),
        }
        if len(created_orders) == 1:
            order = created_orders[0]
            response.update({
                "id": order.id, "code": order.code, "status": order.status,
                "payment_status": order.payment_status,
                "payment_method": order.payment_method,
            })
        return jsonify(response), 201
    except ValueError as exc:
        db.session.rollback()
        return jsonify({"error": str(exc)}), 400
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Falha ao processar checkout")
        return jsonify({"error": "Erro ao processar o checkout, tente novamente."}), 500


# ═══════════════════════════════════════════════════════════════
# ORDERS — leitura
# ═══════════════════════════════════════════════════════════════

@api_bp.get("/orders")
@require_auth
def my_orders():
    stmt = (Order.query.options(joinedload(Order.delivery))
            .filter_by(customer_id=g.current_user.id)
            .order_by(Order.created_at.desc()))
    try:
        stmt = _apply_pagination(stmt)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify([order_summary_json(x) for x in stmt.all()])


@api_bp.get("/orders/<int:order_id>")
@require_auth
def order_detail(order_id):
    order = (db.session.query(Order).options(
        joinedload(Order.delivery),
        joinedload(Order.items).joinedload(OrderItem.product).joinedload(Product.store),
    ).filter(Order.id == order_id).first())
    if not order:
        return jsonify({"error": "pedido não encontrado"}), 404

    allowed = (order.customer_id == g.current_user.id
               or g.current_user.role == UserRole.ADMIN)
    if g.current_user.role == UserRole.MERCHANT:
        allowed = any(item.product and item.product.store.owner_id == g.current_user.id
                      for item in order.items)
    elif g.current_user.role == UserRole.PROVIDER:
        allowed = order.provider_id == g.current_user.id
    elif g.current_user.role == UserRole.DRIVER:
        allowed = bool(order.delivery
                       and order.delivery.driver_id == g.current_user.id)
    if not allowed:
        return jsonify({"error": "acesso negado"}), 403
    return jsonify({
        **order_summary_json(order),
        "customer_id": order.customer_id,
        "items": [
            {"id": i.id, "product_id": i.product_id, "service_id": i.service_id,
             "name": i.item_name, "type": i.item_type, "quantity": i.quantity,
             "unit_price": money(i.unit_price),
             "total_price": money(i.total_price)}
            for i in order.items
        ],
    })


@api_bp.patch("/merchant/orders/<int:order_id>")
@require_roles(UserRole.MERCHANT, UserRole.ADMIN)
def merchant_update_order(order_id):
    order = (db.session.query(Order)
             .filter_by(id=order_id).with_for_update().first())
    if not order:
        return jsonify({"error": "pedido não encontrado"}), 404

    if g.current_user.role != UserRole.ADMIN:
        is_owner = any(
            item.product and item.product.store.owner_id == g.current_user.id
            for item in order.items
        )
        if not is_owner:
            return jsonify({"error": "acesso negado"}), 403

    data = request.get_json(silent=True) or {}
    new_status = str(data.get("status", "")).strip().lower()
    if not new_status:
        return jsonify({"error": "status é obrigatório"}), 400
    if (g.current_user.role == UserRole.MERCHANT
            and new_status not in MERCHANT_ORDER_STATUSES):
        return jsonify({
            "error": "transição não permitida para merchant"
        }), 403

    charges = []
    try:
        if new_status == OrderStatus.CANCELLED:
            from ..operations import cancel_order_central
            charges = cancel_order_central(
                order, data.get("reason") or "Cancelado pela loja/admin",
                g.current_user.id, collect_charges=True)
        else:
            _apply_order_transition(
                order, new_status,
                reason=data.get("reason"),
                actor_id=g.current_user.id,
            )
    except ValueError as exc:
        db.session.rollback()
        return jsonify({"error": str(exc)}), 409
    db.session.commit()
    if charges:
        from ..operations import delete_gateway_charges
        delete_gateway_charges(charges)
    return jsonify(order_summary_json(order))


# ═══════════════════════════════════════════════════════════════
# APPOINTMENTS
# ═══════════════════════════════════════════════════════════════

@api_bp.post("/appointments")
@require_roles(UserRole.CUSTOMER)
def create_appointment():
    data = request.get_json(silent=True) or {}
    service_id = data.get("service_id") or data.get("serviceId")
    scheduled_at = data.get("scheduled_at")
    if not scheduled_at and data.get("date") and data.get("time"):
        scheduled_at = f"{data['date']}T{data['time']}:00"
    if not service_id or not scheduled_at:
        return jsonify({"error": "service_id e scheduled_at são obrigatórios"}), 400
    try:
        service_id = int(service_id)
    except (TypeError, ValueError):
        return jsonify({"error": "service_id inválido"}), 400

    service = db.session.get(Service, service_id)
    store_unavailable = (service and service.store
                         and not service.store.accepts_appointments)
    if (not service or not service.active or not service.provider
            or not service.provider.active or store_unavailable):
        return jsonify({"error": "serviço indisponível para agendamento"}), 409

    try:
        when = parse_iso_datetime(scheduled_at)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    if when <= utcnow():
        return jsonify({"error": "o horário precisa ser futuro"}), 400

    db.session.query(User.id).filter_by(id=service.provider_id).with_for_update().first()
    duration = service.duration_minutes or 30
    requested_end = when + timedelta(minutes=duration)
    candidates = Appointment.query.filter_by(provider_id=service.provider_id).filter(
        Appointment.status.notin_([AppointmentStatus.CANCELLED,
                                    AppointmentStatus.COMPLETED]),
        Appointment.scheduled_at < requested_end,
    ).all()
    for existing in candidates:
        existing_end = existing.scheduled_at + timedelta(
            minutes=existing.service.duration_minutes or 30
        )
        if existing_end > when:
            return jsonify({"error": "profissional indisponível nesse intervalo"}), 409

    appt = Appointment(
        customer_id=g.current_user.id, service_id=service.id,
        provider_id=service.provider_id, scheduled_at=when,
        notes=data.get("notes"),
    )
    db.session.add(appt)
    db.session.commit()
    return jsonify({
        "id": appt.id, "status": appt.status,
        "scheduled_at": iso_utc(appt.scheduled_at),
        "service": service_json(service),
    }), 201


@api_bp.get("/appointments")
@require_roles(UserRole.CUSTOMER)
def my_appointments():
    stmt = Appointment.query.filter_by(customer_id=g.current_user.id).order_by(
        Appointment.scheduled_at.asc())
    try:
        stmt = _apply_pagination(stmt, default_limit=100)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify([{
        "id": x.id, "status": x.status,
        "scheduled_at": iso_utc(x.scheduled_at), "notes": x.notes,
        "order_id": x.order_id,
        "service": service_json(x.service),
    } for x in stmt.all()])


@api_bp.patch("/appointments/<int:appointment_id>")
@require_roles(UserRole.CUSTOMER)
def customer_update_appointment(appointment_id):
    appointment = (db.session.query(Appointment)
                   .filter_by(id=appointment_id, customer_id=g.current_user.id)
                   .with_for_update().first())
    if not appointment:
        return jsonify({"error": "agendamento não encontrado"}), 404
    data = request.get_json(silent=True) or {}
    status = str(data.get("status", "")).strip().lower()
    if status != AppointmentStatus.CANCELLED:
        return jsonify({"error": "cliente só pode cancelar agendamentos"}), 400
    if appointment.status not in {
        AppointmentStatus.PENDING, AppointmentStatus.CONFIRMED,
    }:
        return jsonify({"error": "agendamento não pode ser cancelado"}), 409

    appointment.status = AppointmentStatus.CANCELLED
    try:
        _cancel_appointment_order(appointment, "cancelado pelo cliente",
                                  g.current_user.id)
    except ValueError as exc:
        db.session.rollback()
        return jsonify({"error": str(exc)}), 409
    db.session.commit()
    return jsonify({"id": appointment.id, "status": appointment.status})


# ═══════════════════════════════════════════════════════════════
# MERCHANT — STORES / PRODUTOS / INVENTÁRIO
# ═══════════════════════════════════════════════════════════════

@api_bp.post("/merchant/stores")
@require_roles(UserRole.MERCHANT, UserRole.ADMIN)
def create_store():
    data = request.get_json(silent=True) or {}
    if not all(str(data.get(k, "")).strip() for k in ("name", "category_id")):
        return jsonify({"error": "name e category_id são obrigatórios"}), 400
    try:
        category_id = int(data["category_id"])
        owner_id = (int(data.get("owner_id", g.current_user.id))
                    if g.current_user.role == UserRole.ADMIN
                    else g.current_user.id)
    except (TypeError, ValueError):
        return jsonify({"error": "category_id ou owner_id inválido"}), 400
    category = db.session.get(Category, category_id)
    if not category:
        return jsonify({"error": "categoria não encontrada"}), 404
    owner = db.session.get(User, owner_id) if owner_id else None
    if not owner or owner.role not in {UserRole.MERCHANT, UserRole.ADMIN}:
        return jsonify({"error": "proprietário inválido para a loja"}), 409
    store = Store(
        owner_id=owner.id, category_id=category.id,
        name=data["name"].strip(), slug=data.get("slug"),
        description=data.get("description"), image_url=data.get("image_url"),
        address=data.get("address"), city=data.get("city"),
        state=data.get("state"), zip_code=data.get("zip_code"),
        accepts_orders=as_bool(data.get("accepts_orders"), True),
        accepts_appointments=as_bool(data.get("accepts_appointments"), False),
        accepts_services=as_bool(data.get("accepts_services"), False),
    )
    db.session.add(store)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return jsonify({"error": "slug já cadastrado"}), 409
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Erro ao criar loja")
        return jsonify({"error": "erro interno ao criar loja"}), 500
    return jsonify(store_json(store)), 201


@api_bp.get("/merchant/dashboard")
@api_bp.get("/dashboard/merchant")
@require_roles(UserRole.MERCHANT, UserRole.ADMIN)
def merchant_dashboard():
    if g.current_user.role != UserRole.ADMIN:
        stores = Store.query.filter_by(owner_id=g.current_user.id).all()
    else:
        stores = Store.query.all()
    allowed_store_ids = [s.id for s in stores]

    try:
        selected_store_id = (int(request.args["store_id"])
                             if request.args.get("store_id") else None)
        period_start, period_end, date_from, date_to = parse_period_args()
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    if selected_store_id and selected_store_id not in allowed_store_ids:
        return jsonify({"error": "loja inválida ou sem permissão"}), 403
    store_ids = [selected_store_id] if selected_store_id else allowed_store_ids

    if not store_ids:
        product_count = service_count = low_stock_count = 0
        inventory_value = Decimal("0")
    else:
        base = Product.query.filter(Product.store_id.in_(store_ids))
        product_count = base.count()
        service_count = Service.query.filter(
            Service.store_id.in_(store_ids)).count()
        low_stock_count = base.filter(
            Product.active.is_(True),
            Product.stock <= Product.minimum_stock,
        ).count()
        inventory_value = db.session.query(
            func.coalesce(func.sum(Product.price * Product.stock), 0)
        ).filter(Product.store_id.in_(store_ids)).scalar() or Decimal("0")

    order_count = 0
    gross_revenue = platform_fees = paid_revenue = Decimal("0")
    if store_ids:
        agg = (db.session.query(
            func.count(func.distinct(OrderItem.order_id)),
            func.coalesce(func.sum(OrderItem.total_price), 0),
            func.coalesce(func.sum(OrderItem.total_price * func.coalesce(
                Store.commission_rate, 0)), 0),
            func.coalesce(func.sum(case(
                (Order.payment_status == PaymentStatus.PAID,
                 OrderItem.total_price), else_=0)), 0),
        ).select_from(OrderItem)
         .join(Order, OrderItem.order_id == Order.id)
         .join(Product, OrderItem.product_id == Product.id)
         .join(Store, Product.store_id == Store.id)
         .filter(
             Store.id.in_(store_ids),
             Order.created_at.between(period_start, period_end),
             Order.status != OrderStatus.CANCELLED,
         ).one())
        order_count, gross_revenue, platform_fees, paid_revenue = agg
        gross_revenue = Decimal(gross_revenue or 0)
        platform_fees = Decimal(platform_fees or 0)
        paid_revenue = Decimal(paid_revenue or 0)

    net_revenue = gross_revenue - platform_fees
    return jsonify({
        "stores": [store_json(s) for s in stores],
        "selected_store_id": selected_store_id,
        "period": {"date_from": date_from, "date_to": date_to},
        "product_count": product_count, "service_count": service_count,
        "low_stock_count": low_stock_count,
        "inventory_value": money(inventory_value),
        "orders_count": order_count, "revenue": money(gross_revenue),
        "finance": {
            "gross_revenue": float(gross_revenue),
            "platform_fees": float(platform_fees),
            "net_revenue": float(net_revenue),
            "paid_revenue": float(paid_revenue),
            "average_ticket": (float(gross_revenue / order_count)
                               if order_count else 0),
        },
    })


@api_bp.post("/merchant/stores/<int:store_id>/products")
@require_roles(UserRole.MERCHANT, UserRole.ADMIN)
def merchant_create_product(store_id):
    store, error = owned_store(store_id)
    if error:
        return error
    data = request.get_json(silent=True) or {}
    required = ("name", "category_id", "price")
    if any(data.get(k) in (None, "") for k in required):
        return jsonify({"error": "name, category_id e price são obrigatórios"}), 400
    try:
        category_id = int(data["category_id"])
    except (TypeError, ValueError):
        return jsonify({"error": "category_id inválido"}), 400
    category = db.session.get(Category, category_id)
    if not category:
        return jsonify({"error": "categoria não encontrada"}), 404
    try:
        price = parse_decimal(data["price"], "price", minimum=Decimal("0"))
        stock = _parse_int_field(data.get("stock", 0), "stock", minimum=0)
        minimum_stock = _parse_int_field(
            data.get("minimum_stock", 5), "minimum_stock", minimum=0)
    except (TypeError, ValueError) as exc:
        return jsonify({"error": str(exc)}), 400

    product = Product(
        store_id=store.id, category_id=category.id,
        name=data["name"].strip(), description=data.get("description"),
        sku=data.get("sku"), price=price, stock=0,
        minimum_stock=minimum_stock, image_url=data.get("image_url"),
        active=True,
    )
    db.session.add(product)
    try:
        db.session.flush()
        if stock:
            adjust_stock(product, stock, StockMovementType.INITIAL,
                         actor_id=g.current_user.id, reason="Saldo inicial")
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return jsonify({"error": "SKU já cadastrado"}), 409
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Erro ao criar produto")
        return jsonify({"error": "erro interno ao criar produto"}), 500
    return jsonify(product_json(product)), 201


@api_bp.get("/merchant/products")
@require_roles(UserRole.MERCHANT, UserRole.ADMIN)
def merchant_products():
    query = Product.query.join(Store, Product.store_id == Store.id)
    if g.current_user.role != UserRole.ADMIN:
        query = query.filter(Store.owner_id == g.current_user.id)
    if request.args.get("store_id"):
        try:
            query = query.filter(Product.store_id == int(request.args["store_id"]))
        except ValueError:
            return jsonify({"error": "store_id inválido"}), 400
    stock_status = str(request.args.get("stock_status", "")).lower()
    if stock_status == "low":
        query = query.filter(Product.stock > 0,
                             Product.stock <= Product.minimum_stock)
    elif stock_status == "out":
        query = query.filter(Product.stock <= 0)
    elif stock_status == "ok":
        query = query.filter(Product.stock > Product.minimum_stock)
    if request.args.get("q"):
        like = f"%{request.args['q'].strip()}%"
        query = query.filter(or_(Product.name.ilike(like),
                                 Product.sku.ilike(like)))
    try:
        query = _apply_pagination(query.order_by(Product.name))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify([
        product_json(p) | {"active": p.active} for p in query.all()
    ])


@api_bp.get("/merchant/inventory")
@require_roles(UserRole.MERCHANT, UserRole.ADMIN)
def merchant_inventory():
    query = Product.query.join(Store, Product.store_id == Store.id)
    if g.current_user.role != UserRole.ADMIN:
        query = query.filter(Store.owner_id == g.current_user.id)
    if request.args.get("store_id"):
        try:
            query = query.filter(Product.store_id == int(request.args["store_id"]))
        except ValueError:
            return jsonify({"error": "store_id inválido"}), 400
    products = query.order_by(Product.stock.asc(), Product.name.asc()).all()
    inventory_value = sum((p.price * p.stock for p in products), Decimal("0"))
    return jsonify({
        "summary": {
            "products": len(products),
            "units": sum(p.stock for p in products),
            "low_stock": sum(0 < p.stock <= p.minimum_stock for p in products),
            "out_of_stock": sum(p.stock <= 0 for p in products),
            "inventory_value": money(inventory_value),
        },
        "items": [product_json(p) | {"active": p.active} for p in products],
    })


@api_bp.get("/merchant/stock-movements")
@require_roles(UserRole.MERCHANT, UserRole.ADMIN)
def merchant_stock_movements():
    query = (StockMovement.query
             .options(joinedload(StockMovement.product))
             .join(Product, StockMovement.product_id == Product.id)
             .join(Store, Product.store_id == Store.id))
    if g.current_user.role != UserRole.ADMIN:
        query = query.filter(Store.owner_id == g.current_user.id)
    if request.args.get("store_id"):
        try:
            query = query.filter(Product.store_id == int(request.args["store_id"]))
        except ValueError:
            return jsonify({"error": "store_id inválido"}), 400
    if request.args.get("product_id"):
        try:
            query = query.filter(
                StockMovement.product_id == int(request.args["product_id"]))
        except ValueError:
            return jsonify({"error": "product_id inválido"}), 400
    movement_type = str(request.args.get("type", "")).strip().lower()
    if movement_type:
        if movement_type not in StockMovementType.ALL:
            valid = ", ".join(sorted(StockMovementType.ALL))
            return jsonify({"error": f"type inválido; use um de: {valid}"}), 400
        query = query.filter(StockMovement.type == movement_type)
    if any(request.args.get(k) for k in ("period", "date_from", "date_to")):
        try:
            period_start, period_end, _, _ = parse_period_args(default_days=30)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        query = query.filter(StockMovement.created_at.between(period_start, period_end))
    try:
        limit = min(max(int(request.args.get("limit", 50)), 1), 200)
    except ValueError:
        return jsonify({"error": "limit inválido"}), 400
    rows = query.order_by(StockMovement.created_at.desc()).limit(limit).all()
    return jsonify([stock_movement_json(row) for row in rows])


@api_bp.post("/merchant/products/<int:product_id>/movements")
@require_roles(UserRole.MERCHANT, UserRole.ADMIN)
def merchant_create_movement(product_id):
    product = (db.session.query(Product)
               .filter_by(id=product_id).with_for_update().first())
    if not product:
        return jsonify({"error": "produto não encontrado"}), 404
    if (g.current_user.role != UserRole.ADMIN
            and product.store.owner_id != g.current_user.id):
        return jsonify({"error": "acesso negado"}), 403

    data = request.get_json(silent=True) or {}
    movement_type = str(data.get("type") or "").strip().lower()
    reason = str(data.get("reason") or "").strip() or None
    if movement_type not in StockMovementType.MANUAL_TYPES:
        valid = ", ".join(sorted(StockMovementType.MANUAL_TYPES))
        return jsonify({"error": f"type deve ser um de: {valid}"}), 400
    if movement_type in StockMovementType.REQUIRE_REASON and not reason:
        return jsonify({
            "error": f"reason é obrigatório para type={movement_type}"
        }), 400
    try:
        qty_int = _parse_int_field(data.get("quantity"), "quantity", minimum=1)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    signed = qty_int * StockMovementType.DIRECTIONS[movement_type]
    try:
        adjust_stock(product, signed, movement_type,
                     actor_id=g.current_user.id, reason=reason)
        db.session.commit()
    except ValueError as exc:
        db.session.rollback()
        return jsonify({"error": str(exc)}), 409
    return jsonify({
        "product_id": product.id, "type": movement_type,
        "quantity": signed, "stock_after": product.stock,
    }), 201


@api_bp.post("/merchant/inventory/count")
@require_roles(UserRole.MERCHANT, UserRole.ADMIN)
def merchant_inventory_count():
    data = request.get_json(silent=True)
    if not isinstance(data, list) or not data:
        return jsonify({
            "error": "esperado array não-vazio de {product_id, counted_stock}"
        }), 400
    if len(data) > 500:
        return jsonify({"error": "máximo de 500 itens por chamada"}), 400
    try:
        ids = [_parse_int_field(e["product_id"], "product_id", minimum=1)
               for e in data]
    except (KeyError, TypeError, ValueError):
        return jsonify({"error": "product_id inválido em algum item"}), 400

    products = (db.session.query(Product)
                .filter(Product.id.in_(ids)).with_for_update().all())
    by_id = {p.id: p for p in products}

    for pid in ids:
        product = by_id.get(pid)
        if not product:
            db.session.rollback()
            return jsonify({"error": f"produto {pid} não encontrado"}), 404
        if (g.current_user.role != UserRole.ADMIN
                and product.store.owner_id != g.current_user.id):
            db.session.rollback()
            return jsonify({"error": f"produto {pid} não pertence à sua loja"}), 403

    validated = []
    for entry in data:
        pid = int(entry["product_id"])
        try:
            counted = _parse_int_field(
                entry.get("counted_stock"), "counted_stock", minimum=0)
        except ValueError as exc:
            db.session.rollback()
            return jsonify({
                "error": f"counted_stock inválido para produto {pid}: {exc}"
            }), 400
        validated.append((pid, counted, entry.get("reason")))

    diverged = []
    try:
        for pid, counted, reason in validated:
            product = by_id[pid]
            delta = counted - product.stock
            if delta == 0:
                continue
            adjust_stock(product, delta, StockMovementType.ADJUSTMENT,
                         actor_id=g.current_user.id,
                         reason=str(reason or "Contagem de inventário").strip())
            diverged.append({
                "product_id": product.id, "name": product.name,
                "before": counted - delta, "after": counted, "delta": delta,
            })
        db.session.commit()
    except ValueError as exc:
        db.session.rollback()
        return jsonify({"error": str(exc)}), 409
    return jsonify({"counted": len(data), "diverged": len(diverged),
                    "details": diverged})


@api_bp.get("/merchant/inventory/alerts")
@require_roles(UserRole.MERCHANT, UserRole.ADMIN)
def merchant_inventory_alerts():
    query = Product.query.join(Store, Product.store_id == Store.id).filter(
        Product.active.is_(True))
    if g.current_user.role != UserRole.ADMIN:
        query = query.filter(Store.owner_id == g.current_user.id)
    if request.args.get("store_id"):
        try:
            query = query.filter(Product.store_id == int(request.args["store_id"]))
        except ValueError:
            return jsonify({"error": "store_id inválido"}), 400
    out_rows = query.filter(Product.stock <= 0).order_by(Product.stock.asc()).all()
    low_rows = query.filter(
        Product.stock > 0, Product.stock <= Product.minimum_stock
    ).order_by(Product.stock.asc()).all()
    total = query.filter(Product.stock <= Product.minimum_stock).count()
    return jsonify({
        "out_of_stock": [product_json(p) for p in out_rows],
        "low_stock": [product_json(p) for p in low_rows],
        "total": total,
    })


@api_bp.patch("/merchant/products/<int:product_id>")
@require_roles(UserRole.MERCHANT, UserRole.ADMIN)
def merchant_update_product(product_id):
    product = (db.session.query(Product)
               .filter_by(id=product_id).with_for_update().first())
    if not product:
        return jsonify({"error": "produto não encontrado"}), 404
    if (g.current_user.role != UserRole.ADMIN
            and product.store.owner_id != g.current_user.id):
        return jsonify({"error": "acesso negado"}), 403

    data = request.get_json(silent=True) or {}

    updates = {}
    if "name" in data:
        name = str(data["name"]).strip()
        if not name:
            return jsonify({"error": "nome não pode ser vazio"}), 400
        updates["name"] = name
    if "price" in data:
        try:
            updates["price"] = parse_decimal(data["price"], "price",
                                             minimum=Decimal("0"))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
    if "minimum_stock" in data:
        try:
            updates["minimum_stock"] = _parse_int_field(
                data["minimum_stock"], "minimum_stock", minimum=0)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
    if "category_id" in data:
        try:
            category_id = int(data["category_id"])
        except (TypeError, ValueError):
            return jsonify({"error": "category_id inválido"}), 400
        category = db.session.get(Category, category_id)
        if not category:
            return jsonify({"error": "categoria não encontrada"}), 404
        updates["category_id"] = category.id
    if "stock" in data:
        try:
            target_stock = _parse_int_field(data["stock"], "stock", minimum=0)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
    else:
        target_stock = None

    for key, value in updates.items():
        setattr(product, key, value)
    for field in ("description", "sku", "image_url"):
        if field in data:
            setattr(product, field, data[field])
    if "active" in data:
        product.active = as_bool(data["active"])

    if target_stock is not None:
        delta = target_stock - product.stock
        if delta:
            try:
                adjust_stock(product, delta, StockMovementType.ADJUSTMENT,
                             actor_id=g.current_user.id,
                             reason=data.get("stock_reason") or "Ajuste no cadastro")
            except ValueError as exc:
                db.session.rollback()
                return jsonify({"error": str(exc)}), 409

    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return jsonify({"error": "SKU já cadastrado"}), 409
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Erro ao atualizar produto")
        return jsonify({"error": "erro interno ao atualizar produto"}), 500
    return jsonify(product_json(product) | {"active": product.active})


@api_bp.patch("/merchant/products/<int:product_id>/stock")
@require_roles(UserRole.MERCHANT, UserRole.ADMIN)
def merchant_update_stock(product_id):
    product = (db.session.query(Product)
               .filter_by(id=product_id).with_for_update().first())
    if not product:
        return jsonify({"error": "produto não encontrado"}), 404
    if (g.current_user.role != UserRole.ADMIN
            and product.store.owner_id != g.current_user.id):
        return jsonify({"error": "acesso negado"}), 403
    data = request.get_json(silent=True) or {}
    try:
        target = (int(data["stock"]) if "stock" in data
                  else product.stock + int(data.get("delta", 0)))
    except (TypeError, ValueError):
        return jsonify({"error": "stock ou delta deve ser inteiro"}), 400
    if target < 0:
        return jsonify({"error": "estoque não pode ficar negativo"}), 409
    delta = target - product.stock
    if delta:
        adjust_stock(product, delta, StockMovementType.ADJUSTMENT,
                     actor_id=g.current_user.id,
                     reason=str(data.get("reason") or "Ajuste manual").strip())
    db.session.commit()
    return jsonify(product_json(product) | {"active": product.active})


@api_bp.delete("/merchant/products/<int:product_id>")
@require_roles(UserRole.MERCHANT, UserRole.ADMIN)
def merchant_archive_product(product_id):
    product = db.session.get(Product, product_id)
    if not product:
        return jsonify({"error": "produto não encontrado"}), 404
    if (g.current_user.role != UserRole.ADMIN
            and product.store.owner_id != g.current_user.id):
        return jsonify({"error": "acesso negado"}), 403
    product.active = False
    db.session.commit()
    return jsonify({"id": product.id, "active": False,
                    "message": "produto arquivado"})


@api_bp.post("/merchant/stores/<int:store_id>/services")
@require_roles(UserRole.MERCHANT, UserRole.ADMIN)
def merchant_create_service(store_id):
    store, error = owned_store(store_id)
    if error:
        return error
    data = request.get_json(silent=True) or {}
    required = ("name", "category_id", "price")
    if any(data.get(k) in (None, "") for k in required):
        return jsonify({"error": "name, category_id e price são obrigatórios"}), 400
    try:
        category_id = int(data["category_id"])
    except (TypeError, ValueError):
        return jsonify({"error": "category_id inválido"}), 400
    category = db.session.get(Category, category_id)
    if not category:
        return jsonify({"error": "categoria não encontrada"}), 404
    try:
        price = parse_decimal(data["price"], "price", minimum=Decimal("0"))
        duration = _parse_int_field(data.get("duration_minutes", 30),
                                    "duration_minutes", minimum=1)
    except (TypeError, ValueError) as exc:
        return jsonify({"error": str(exc)}), 400

    service = Service(
        provider_id=store.owner_id, store_id=store.id,
        category_id=category.id, title=data["name"].strip(),
        description=data.get("description"), image_url=data.get("image_url"),
        pricing_model=ServicePricingModel.FIXED,
        duration_minutes=duration, price=price,
        modality=data.get("modality", ServiceModality.AT_SHOP),
        active=True,
    )
    db.session.add(service)
    store.accepts_appointments = True
    store.accepts_services = True
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return jsonify({"error": "serviço duplicado"}), 409
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Erro ao criar serviço")
        return jsonify({"error": "erro interno ao criar serviço"}), 500
    return jsonify(service_json(service)), 201


# ═══════════════════════════════════════════════════════════════
# MERCHANT — APPOINTMENTS
# ═══════════════════════════════════════════════════════════════

@api_bp.patch("/merchant/appointments/<int:appointment_id>")
@require_roles(UserRole.MERCHANT, UserRole.ADMIN)
def merchant_update_appointment(appointment_id):
    appointment = (db.session.query(Appointment)
                   .filter_by(id=appointment_id).with_for_update().first())
    if not appointment:
        return jsonify({"error": "agendamento não encontrado"}), 404
    if g.current_user.role != UserRole.ADMIN:
        store = appointment.service.store
        if not store or store.owner_id != g.current_user.id:
            return jsonify({"error": "acesso negado"}), 403

    status = str((request.get_json(silent=True) or {})
                 .get("status", "")).strip().lower()
    if status not in {AppointmentStatus.PENDING, AppointmentStatus.CONFIRMED,
                       AppointmentStatus.COMPLETED, AppointmentStatus.CANCELLED}:
        return jsonify({"error": "status inválido"}), 400
    if status == appointment.status:
        return jsonify({"id": appointment.id, "status": appointment.status})

    transitions = {
        AppointmentStatus.PENDING: {AppointmentStatus.CONFIRMED,
                                     AppointmentStatus.CANCELLED},
        AppointmentStatus.CONFIRMED: {AppointmentStatus.COMPLETED,
                                       AppointmentStatus.CANCELLED},
    }
    if status not in transitions.get(appointment.status, set()):
        return jsonify({"error": "transição de status inválida"}), 409

    appointment.status = status
    try:
        if status == AppointmentStatus.CONFIRMED:
            _ensure_appointment_order(appointment)
        elif status == AppointmentStatus.COMPLETED:
            _complete_appointment(appointment, g.current_user.id)
        elif status == AppointmentStatus.CANCELLED:
            _cancel_appointment_order(appointment, "cancelado pela loja",
                                      g.current_user.id)
    except ValueError as exc:
        db.session.rollback()
        return jsonify({"error": str(exc)}), 409
    db.session.commit()
    return jsonify({"id": appointment.id, "status": appointment.status,
                    "order_id": appointment.order_id})


@api_bp.get("/merchant/appointments")
@require_roles(UserRole.MERCHANT, UserRole.ADMIN)
def merchant_appointments():
    query = Appointment.query.join(
        Service, Appointment.service_id == Service.id
    ).join(Store, Service.store_id == Store.id)
    if g.current_user.role != UserRole.ADMIN:
        query = query.filter(Store.owner_id == g.current_user.id)
    try:
        query = _apply_pagination(
            query.order_by(Appointment.scheduled_at.asc()), default_limit=200)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    rows = query.all()
    return jsonify([{
        "id": x.id, "status": x.status, "scheduled_at": iso_utc(x.scheduled_at),
        "customer": user_json(x.customer), "service": service_json(x.service),
        "order_id": x.order_id,
    } for x in rows])


# ═══════════════════════════════════════════════════════════════
# ADMIN
# ═══════════════════════════════════════════════════════════════

@api_bp.post("/admin/users")
@require_roles(UserRole.ADMIN)
def admin_create_user():
    data = request.get_json(silent=True) or {}
    if not all(str(data.get(k, "")).strip()
               for k in ("name", "email", "password", "role")):
        return jsonify({
            "error": "name, email, password e role são obrigatórios"
        }), 400
    if len(str(data["password"])) < 8:
        return jsonify({
            "error": "password deve possuir ao menos 8 caracteres"
        }), 400
    role = str(data["role"]).strip().lower()
    if role not in UserRole.ALL:
        return jsonify({
            "error": "role deve ser customer, merchant, provider, driver ou admin"
        }), 400
    if role == UserRole.DRIVER:
        return jsonify({
            "error": "crie motoristas via POST /admin/drivers"
        }), 409

    email = data["email"].strip().lower()
    user = User(name=data["name"].strip(), email=email,
                password_hash=generate_password_hash(data["password"]),
                phone=data.get("phone"), role=role)
    db.session.add(user)
    try:
        db.session.flush()
        if role == UserRole.CUSTOMER:
            db.session.add(Cart(customer_id=user.id))
        elif role == UserRole.PROVIDER:
            db.session.add(ServiceProviderProfile(user_id=user.id))
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return jsonify({"error": "e-mail já cadastrado"}), 409
    return jsonify(user_json(user)), 201


@api_bp.patch("/admin/users/<int:user_id>")
@require_roles(UserRole.ADMIN)
def admin_update_user(user_id):
    user = (db.session.query(User)
            .filter_by(id=user_id).with_for_update().first())
    if not user:
        return jsonify({"error": "usuário não encontrado"}), 404
    if user.id == g.current_user.id:
        return jsonify({"error": "não pode alterar a própria conta"}), 409

    data = request.get_json(silent=True) or {}
    diff = {}

    if "name" in data:
        name = str(data["name"]).strip()
        if not name:
            return jsonify({"error": "nome não pode ser vazio"}), 400
        if name != user.name:
            diff["name"] = {"from": user.name, "to": name}
            user.name = name

    if "phone" in data:
        raw = data["phone"]
        new_phone = None if raw is None else (str(raw).strip() or None)
        if new_phone != user.phone:
            diff["phone"] = {"from": user.phone, "to": new_phone}
            user.phone = new_phone

    if "active" in data:
        new_active = as_bool(data["active"])
        if new_active != user.active:
            diff["active"] = {"from": user.active, "to": new_active}
            user.active = new_active
            if not new_active:
                revoke_user_sessions(user.id)

    if data.get("password"):
        if len(str(data["password"])) < 8:
            return jsonify({
                "error": "password deve possuir ao menos 8 caracteres"}), 400
        user.password_hash = generate_password_hash(str(data["password"]))
        diff["password_changed"] = True
        revoke_user_sessions(user.id)

    if "role" in data:
        new_role = str(data["role"]).strip().lower()
        if new_role not in UserRole.ALL:
            return jsonify({"error": "role inválida"}), 400
        if new_role != user.role:
            if new_role == UserRole.DRIVER and not user.driver_profile:
                return jsonify({
                    "error": "crie o motorista via /admin/drivers para "
                             "registrar documento, CNH e placa"
                }), 409
            if new_role == UserRole.CUSTOMER and not user.cart:
                db.session.add(Cart(customer_id=user.id))
            if new_role == UserRole.PROVIDER and not user.provider_profile:
                db.session.add(ServiceProviderProfile(user_id=user.id))
            diff["role"] = {"from": user.role, "to": new_role}
            user.role = new_role

    if not diff:
        return jsonify(user_json(user))

    db.session.add(AuditLog(
        actor_id=g.current_user.id,
        action="user.update",
        entity="user",
        entity_id=user.id,
        diff=diff,
        ip=request.remote_addr,
    ))
    db.session.commit()
    return jsonify(user_json(user))


@api_bp.post("/admin/drivers")
@require_roles(UserRole.ADMIN)
def admin_create_driver():
    data = request.get_json(silent=True) or {}
    required = ("name", "email", "password", "document",
                "license_number", "vehicle_type", "vehicle_plate")
    if any(not str(data.get(k, "")).strip() for k in required):
        return jsonify({"error": f"campos obrigatórios: {', '.join(required)}"}), 400
    if len(str(data["password"])) < 8:
        return jsonify({
            "error": "password deve possuir ao menos 8 caracteres"
        }), 400
    email = str(data["email"]).strip().lower()

    driver = User(name=str(data["name"]).strip(), email=email,
                  password_hash=generate_password_hash(str(data["password"])),
                  phone=data.get("phone"), role=UserRole.DRIVER)
    db.session.add(driver)
    try:
        db.session.flush()
        db.session.add(DriverProfile(
            user_id=driver.id, document=str(data["document"]).strip(),
            license_number=str(data["license_number"]).strip(),
            vehicle_type=str(data["vehicle_type"]).strip().lower(),
            vehicle_plate=str(data["vehicle_plate"]).strip().upper(),
            approved=as_bool(data.get("approved"), True),
            available=as_bool(data.get("available"), False),
        ))
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return jsonify({
            "error": "e-mail, documento, CNH ou placa já cadastrados"
        }), 409
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Erro ao criar motorista")
        return jsonify({"error": "erro interno ao criar motorista"}), 500
    return jsonify({
        **user_json(driver),
        "driver_profile": driver_profile_json(driver.driver_profile),
    }), 201


@api_bp.get("/admin/dashboard")
@api_bp.get("/dashboard/admin")
@require_roles(UserRole.ADMIN)
def admin_dashboard():
    revenue = db.session.query(
        func.coalesce(func.sum(Order.total_amount), 0)
    ).filter(Order.payment_status == PaymentStatus.PAID).scalar()
    platform_revenue = db.session.query(
        func.coalesce(func.sum(Order.commission_value), 0)
    ).filter(Order.payment_status == PaymentStatus.PAID,
             Order.status != OrderStatus.CANCELLED).scalar()
    users_by_role = dict(db.session.query(
        User.role, func.count(User.id)).group_by(User.role).all())
    orders_by_status = dict(db.session.query(
        Order.status, func.count(Order.id)).group_by(Order.status).all())
    deliveries_by_status = dict(db.session.query(
        Delivery.status, func.count(Delivery.id)).group_by(Delivery.status).all())
    recent_orders = (Order.query.options(joinedload(Order.delivery))
                     .order_by(Order.created_at.desc()).limit(10).all())
    return jsonify({
        "kpis": {
            "users": User.query.count(), "stores": Store.query.count(),
            "orders": Order.query.count(),
            "drivers": User.query.filter_by(role=UserRole.DRIVER).count(),
            "available_drivers": DriverProfile.query.filter_by(
                approved=True, available=True).count(),
            "gross_revenue": money(revenue),
            "platform_revenue": money(platform_revenue),
        },
        "users_by_role": users_by_role,
        "orders_by_status": orders_by_status,
        "deliveries_by_status": deliveries_by_status,
        "recent_orders": [order_summary_json(o) for o in recent_orders],
    })


@api_bp.get("/admin/finance")
@require_roles(UserRole.ADMIN)
def admin_finance():
    try:
        period_start, period_end, date_from, date_to = parse_period_args()
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    rows = (db.session.query(
        Order.payment_status, func.count(Order.id),
        func.coalesce(func.sum(Order.total_amount), 0),
        func.coalesce(func.sum(Order.commission_value), 0),
        func.coalesce(func.sum(Order.delivery_fee), 0),
    ).filter(
        Order.created_at.between(period_start, period_end),
        Order.status != OrderStatus.CANCELLED,
    ).group_by(Order.payment_status).all())
    paid = next((r for r in rows if r[0] == PaymentStatus.PAID), None)
    pending = next((r for r in rows if r[0] == PaymentStatus.PENDING), None)
    total_count = sum(r[1] for r in rows)
    paid_count = paid[1] if paid else 0
    pending_count = pending[1] if pending else 0
    gmv = Decimal(paid[2] or 0) if paid else Decimal("0")
    commissions = Decimal(paid[3] or 0) if paid else Decimal("0")
    delivery_fees = Decimal(paid[4] or 0) if paid else Decimal("0")
    pending_receivables = Decimal(pending[2] or 0) if pending else Decimal("0")

    txn_agg = (db.session.query(
        Transaction.status, func.count(Transaction.id),
        func.coalesce(func.sum(Transaction.amount), 0),
    ).filter(Transaction.created_at.between(period_start, period_end))
     .group_by(Transaction.status).all())
    txn_count = sum(r[1] for r in txn_agg)
    settled = sum((Decimal(r[2] or 0) for r in txn_agg
                   if r[0] == TransactionStatus.SETTLED), Decimal("0"))
    open_amount = sum((Decimal(r[2] or 0) for r in txn_agg
                       if r[0] == TransactionStatus.PENDING), Decimal("0"))

    return jsonify({
        "period": {"date_from": date_from, "date_to": date_to},
        "orders": {"total": total_count, "paid": paid_count,
                   "pending": pending_count},
        "gmv": float(gmv), "gross_revenue": float(gmv),
        "platform_revenue": money(commissions),
        "delivery_fees": money(delivery_fees),
        "pending_receivables": money(pending_receivables),
        "transactions": {"count": txn_count,
                         "settled_amount": money(settled),
                         "open_amount": money(open_amount)},
    })


@api_bp.get("/admin/transactions")
@require_roles(UserRole.ADMIN)
def admin_transactions():
    query = Transaction.query
    status = str(request.args.get("status", "")).strip().lower()
    beneficiary = str(request.args.get("beneficiary", "")).strip().lower()
    transaction_type = str(request.args.get("type", "")).strip().lower()
    if status:
        query = query.filter(Transaction.status == status)
    if beneficiary:
        query = query.filter(Transaction.beneficiary == beneficiary)
    if transaction_type:
        query = query.filter(Transaction.type == transaction_type)
    raw_order_id = str(request.args.get("order_id", "")).strip()
    if raw_order_id:
        try:
            order_id = int(raw_order_id)
        except (TypeError, ValueError):
            return jsonify({"error": "order_id inválido"}), 400
        if order_id < 1:
            return jsonify({"error": "order_id inválido"}), 400
        query = query.filter(Transaction.order_id == order_id)
    try:
        limit = min(max(int(request.args.get("limit", 100)), 1), 500)
        offset = max(int(request.args.get("offset", 0)), 0)
    except (TypeError, ValueError):
        return jsonify({"error": "limit/offset inválido"}), 400
    # Total do filtro (antes da paginação) para o painel exibir
    # "mostrando X de Y" sem quebrar o contrato de lista da rota.
    total = query.count()
    rows = (query.order_by(Transaction.created_at.desc(), Transaction.id.desc())
            .limit(limit).offset(offset).all())
    response = jsonify([admin_transaction_json(tx) for tx in rows])
    response.headers["X-Total-Count"] = str(total)
    return response


@api_bp.patch("/admin/transactions/<int:transaction_id>/settle")
@require_roles(UserRole.ADMIN)
def admin_settle_transaction(transaction_id):
    transaction = (db.session.query(Transaction)
                   .filter_by(id=transaction_id).with_for_update().first())
    if not transaction:
        return jsonify({"error": "transação não encontrada"}), 404
    if transaction.status == TransactionStatus.SETTLED:
        return jsonify(admin_transaction_json(transaction))  # idempotente
    reason = _settle_block_reason(transaction)
    if reason:
        db.session.rollback()
        return jsonify({"error": reason}), 409
    transaction.status = TransactionStatus.SETTLED
    transaction.settled_at = utcnow()
    db.session.add(AuditLog(
        actor_id=g.current_user.id, action="transaction.settle",
        entity="transaction", entity_id=transaction.id,
        diff={"amount": str(transaction.amount),
              "beneficiary": transaction.beneficiary,
              "beneficiary_id": transaction.beneficiary_id,
              "order_id": transaction.order_id},
        ip=request.remote_addr))
    db.session.commit()
    return jsonify(admin_transaction_json(transaction))


@api_bp.post("/admin/orders/<int:order_id>/mark-paid")
@require_roles(UserRole.ADMIN)
def admin_mark_order_paid(order_id):
    """Simula confirmação de pagamento — apenas em dev/sandbox."""
    if not current_app.config.get("ASAAS_ENABLED"):
        return jsonify({"error": "Asaas desabilitado"}), 400
    if current_app.config.get("ASAAS_ENV") == "production":
        return jsonify({"error": "operação não permitida em produção"}), 403

    order = db.session.get(Order, order_id)
    if not order:
        return jsonify({"error": "pedido não encontrado"}), 404
    if order.payment_status == PaymentStatus.PAID:
        return jsonify({"error": "pedido já pago"}), 409

    order.payment_status = PaymentStatus.PAID
    if hasattr(order, "paid_at"):
        order.paid_at = utcnow()

    db.session.add(AuditLog(
        actor_id=g.current_user.id,
        action="order.mark_paid_manual",
        entity="order",
        entity_id=order.id,
        diff={"payment_status": {"to": "paid", "manual": True}},
        ip=request.remote_addr,
    ))
    db.session.commit()
    return jsonify(order_summary_json(order))


@api_bp.get("/admin/users")
@require_roles(UserRole.ADMIN)
def admin_users():
    role = request.args.get("role")
    query = User.query
    if role:
        query = query.filter_by(role=role.strip().lower())
    try:
        query = _apply_pagination(query.order_by(User.created_at.desc()))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify([user_json(u) for u in query.all()])


@api_bp.get("/admin/stores")
@require_roles(UserRole.ADMIN)
def admin_stores():
    try:
        rows = _apply_pagination(
            Store.query.order_by(Store.created_at.desc())).all()
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify([
        {**store_json(s), "owner": user_json(s.owner), "active": s.active,
         "address": s.address, "zip_code": s.zip_code}
        for s in rows
    ])


@api_bp.patch("/admin/stores/<int:store_id>")
@require_roles(UserRole.ADMIN)
def admin_update_store(store_id):
    store = db.session.get(Store, store_id)
    if not store:
        return jsonify({"error": "loja não encontrada"}), 404

    data = request.get_json(silent=True) or {}

    for field in ("active", "accepts_orders",
                  "accepts_appointments", "accepts_services"):
        if field in data:
            setattr(store, field, as_bool(data[field]))

    if "name" in data:
        name = str(data["name"]).strip()
        if not name:
            return jsonify({"error": "name não pode ser vazio"}), 400
        store.name = name

    for field in ("description", "address", "city", "state", "zip_code",
                  "image_url"):
        if field in data:
            value = data[field]
            setattr(store, field,
                    None if value is None else str(value).strip() or None)

    if "delivery_fee" in data:
        try:
            new_fee = parse_decimal(data["delivery_fee"], "delivery_fee",
                                    minimum=Decimal("0"),
                                    maximum=MAX_STORE_DELIVERY_FEE)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        if new_fee != get_store_delivery_fee(store):
            db.session.add(AuditLog(
                actor_id=g.current_user.id, action="store.delivery_fee.update",
                entity="store", entity_id=store.id,
                diff={"from": str(store.delivery_fee), "to": str(new_fee)},
                ip=request.remote_addr,
            ))
            store.delivery_fee = new_fee

    if "plan_type" in data:
        plan = str(data["plan_type"]).strip().lower()
        if plan not in {"marketplace", "full_service"}:
            return jsonify({"error": "plan_type deve ser 'marketplace' ou 'full_service'"}), 400
        if not hasattr(store, "plan_type"):
            return jsonify({"error": "plan_type não está habilitado neste schema"}), 400
        if plan != store.plan_type:
            db.session.add(AuditLog(
                actor_id=g.current_user.id, action="store.plan_type.update",
                entity="store", entity_id=store.id,
                diff={"from": store.plan_type, "to": plan},
                ip=request.remote_addr,
            ))
            store.plan_type = plan

    if "commission_rate" in data:
        try:
            rate_pct = parse_decimal(data["commission_rate"], "commission_rate",
                                     minimum=Decimal("0"), maximum=Decimal("100"))
            new_rate = rate_pct / Decimal("100")
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

        if new_rate != store.commission_rate:
            db.session.add(AuditLog(
                actor_id=g.current_user.id, action="store.commission_rate.update",
                entity="store", entity_id=store.id,
                diff={"from": str(store.commission_rate), "to": str(new_rate)},
                ip=request.remote_addr,
            ))
            store.commission_rate = new_rate

    if "delivery_commission_rate" in data:
        try:
            rate_pct = parse_decimal(data["delivery_commission_rate"], "delivery_commission_rate",
                                     minimum=Decimal("0"), maximum=Decimal("100"))
            new_rate = rate_pct / Decimal("100")
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

        if new_rate != store.delivery_commission_rate:
            db.session.add(AuditLog(
                actor_id=g.current_user.id, action="store.delivery_commission_rate.update",
                entity="store", entity_id=store.id,
                diff={"from": str(store.delivery_commission_rate), "to": str(new_rate)},
                ip=request.remote_addr,
            ))
            store.delivery_commission_rate = new_rate

    db.session.commit()
    return jsonify({
        **store_json(store), "owner": user_json(store.owner),
        "active": store.active,
    })


@api_bp.get("/admin/orders")
@require_roles(UserRole.ADMIN)
def admin_orders():
    status = request.args.get("status")
    query = Order.query.options(joinedload(Order.delivery))
    if status:
        query = query.filter_by(status=status.strip().lower())
    try:
        query = _apply_pagination(query.order_by(Order.created_at.desc()))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify([admin_order_json(o) for o in query.all()])


def admin_order_json(o):
    base = order_summary_json(o)
    base["next_statuses"] = order_next_statuses(o)
    return base


def admin_order_detail_json(o):
    """Detalhe operacional do pedido para o painel administrativo.

    Loja(s) derivadas dos itens reais (produto/serviço -> loja);
    pedido de serviço sem loja expõe o prestador. Nenhum campo é
    inventado: tudo vem de Order/OrderItem/User/Store.
    """
    base = admin_order_json(o)
    items = []
    stores = {}
    for item in o.items:
        subject = item.product or item.service
        store = subject.store if subject else None
        if store:
            stores[store.id] = {"id": store.id, "name": store.name}
        items.append({
            "id": item.id,
            "item_name": item.item_name,
            "item_type": item.item_type,
            "product_id": item.product_id,
            "service_id": item.service_id,
            "store_id": store.id if store else None,
            "store_name": store.name if store else None,
            "quantity": item.quantity,
            "unit_price": money(item.unit_price),
            "total_price": money(item.total_price),
        })
    base["customer"] = user_json(o.customer) if o.customer else None
    base["provider"] = user_json(o.provider) if o.provider else None
    base["stores"] = list(stores.values())
    base["store_name"] = (
        ", ".join(store["name"] for store in stores.values()) or None
    )
    base["items"] = items
    base["visit_fee"] = money(o.visit_fee)
    base["notes"] = o.notes
    return base


@api_bp.get("/admin/orders/<int:order_id>")
@require_roles(UserRole.ADMIN)
def admin_order_detail(order_id):
    order = (Order.query.options(
        joinedload(Order.delivery),
        joinedload(Order.customer),
        joinedload(Order.provider),
        joinedload(Order.items),
    ).filter_by(id=order_id).first())
    if not order:
        return jsonify({"error": "pedido não encontrado"}), 404
    return jsonify(admin_order_detail_json(order))


@api_bp.get("/admin/deliveries")
@require_roles(UserRole.ADMIN)
def admin_deliveries():
    status = request.args.get("status")
    query = Delivery.query
    if status:
        query = query.filter_by(status=status.strip().lower())
    try:
        query = _apply_pagination(query.order_by(Delivery.created_at.desc()))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify([delivery_json(d) for d in query.all()])


@api_bp.get("/admin/drivers")
@require_roles(UserRole.ADMIN)
def admin_drivers():
    rows = User.query.filter_by(role=UserRole.DRIVER).order_by(User.name).all()
    return jsonify([{
        **user_json(u),
        "driver_profile": (driver_profile_json(u.driver_profile)
                           if u.driver_profile else None),
    } for u in rows])


@api_bp.patch("/admin/drivers/<int:user_id>")
@require_roles(UserRole.ADMIN)
def admin_update_driver(user_id):
    driver = db.session.get(User, user_id)
    if not driver or driver.role != UserRole.DRIVER or not driver.driver_profile:
        return jsonify({"error": "motorista não encontrado"}), 404
    data = request.get_json(silent=True) or {}
    for field in ("approved", "available"):
        if field in data:
            setattr(driver.driver_profile, field, as_bool(data[field]))
    if "active" in data:
        driver.active = as_bool(data["active"])
        if not driver.active:
            revoke_user_sessions(driver.id)
    db.session.commit()
    return jsonify({
        **user_json(driver),
        "driver_profile": driver_profile_json(driver.driver_profile),
    })


def _delivery_order_block(delivery):
    """Gate de estado do pedido para assign/accept (lote 1)."""
    order = delivery.order
    if order.status not in {OrderStatus.PENDING, OrderStatus.CONFIRMED,
                            OrderStatus.PREPARING, OrderStatus.READY}:
        return "pedido não está em estado entregável"
    if (current_app.config.get("ASAAS_ENABLED")
            and order.payment_method in GATEWAY_PAYMENT_METHODS
            and order.payment_status != PaymentStatus.PAID):
        return "pedido ainda não pago"
    return None


@api_bp.post("/admin/deliveries/<int:delivery_id>/assign")
@require_roles(UserRole.ADMIN)
def admin_assign_delivery(delivery_id):
    delivery = (db.session.query(Delivery)
                .filter_by(id=delivery_id).with_for_update().first())
    if not delivery:
        return jsonify({"error": "entrega não encontrada"}), 404
    block = _delivery_order_block(delivery)
    if block:
        db.session.rollback()
        return jsonify({"error": block}), 409
    driver_id = (request.get_json(silent=True) or {}).get("driver_id")
    driver = db.session.get(User, driver_id) if driver_id else None
    if (not driver or driver.role != UserRole.DRIVER or not driver.active
            or not driver.driver_profile
            or not driver.driver_profile.approved):
        db.session.rollback()
        return jsonify({"error": "motorista inválido ou não aprovado"}), 409
    if delivery.status not in {DeliveryStatus.AWAITING_DRIVER,
                                DeliveryStatus.ASSIGNED}:
        db.session.rollback()
        return jsonify({"error": "entrega não pode mais ser atribuída"}), 409

    fee_rows = (Transaction.query.filter_by(
        order_id=delivery.order_id, type=TransactionType.DELIVERY_FEE,
        status=TransactionStatus.PENDING,
    ).with_for_update().all())
    if len(fee_rows) > 1:
        db.session.rollback()
        return jsonify({"error": "ledger de frete duplicado; requer conciliação"}), 409
    if fee_rows:
        fee_tx = fee_rows[0]
        fee_tx.amount = delivery.delivery_fee
        fee_tx.beneficiary = "driver"
        fee_tx.beneficiary_id = driver.id
    else:
        db.session.add(Transaction(
            order_id=delivery.order_id, type=TransactionType.DELIVERY_FEE,
            amount=delivery.delivery_fee, beneficiary="driver",
            beneficiary_id=driver.id, status=TransactionStatus.PENDING,
        ))
    delivery.driver = driver
    delivery.status = DeliveryStatus.ASSIGNED
    db.session.commit()
    return jsonify(delivery_json(delivery))


@api_bp.get("/admin/audit-log")
@require_roles(UserRole.ADMIN)
def admin_audit_log():
    query = AuditLog.query
    if request.args.get("action"):
        query = query.filter(AuditLog.action == request.args["action"])
    if request.args.get("entity"):
        query = query.filter(AuditLog.entity == request.args["entity"])
    if request.args.get("entity_id"):
        try:
            query = query.filter(AuditLog.entity_id == int(request.args["entity_id"]))
        except (TypeError, ValueError):
            return jsonify({"error": "entity_id inválido"}), 400
    try:
        query = _apply_pagination(query.order_by(AuditLog.created_at.desc()))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify([{
        "id": r.id,
        "actor": user_json(r.actor) if r.actor else None,
        "action": r.action,
        "entity": r.entity,
        "entity_id": r.entity_id,
        "diff": r.diff,
        "ip": r.ip,
        "created_at": iso_utc(r.created_at),
    } for r in query.all()])


# ═══════════════════════════════════════════════════════════════
# DRIVER
# ═══════════════════════════════════════════════════════════════

@api_bp.get("/driver/dashboard")
@require_roles(UserRole.DRIVER)
def driver_dashboard():
    profile = g.current_user.driver_profile
    if not profile:
        return jsonify({"error": "perfil de motorista não cadastrado"}), 409
    try:
        period_start, period_end, date_from, date_to = parse_period_args()
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    active = Delivery.query.filter_by(driver_id=g.current_user.id).filter(
        Delivery.status.in_([
            DeliveryStatus.ASSIGNED, DeliveryStatus.ACCEPTED,
            DeliveryStatus.PICKED_UP,
        ])).all()
    available = Delivery.query.filter_by(
        driver_id=None, status=DeliveryStatus.AWAITING_DRIVER
    ).order_by(Delivery.created_at).all()
    completed_query = (Delivery.query.join(Order, Delivery.order_id == Order.id)
                       .filter(Delivery.driver_id == g.current_user.id,
                               Delivery.status == DeliveryStatus.DELIVERED,
                               Order.payment_status == PaymentStatus.PAID))
    period_filter = completed_query.filter(
        Delivery.delivered_at.between(period_start, period_end))
    period_deliveries = period_filter.order_by(
        Delivery.delivered_at.desc()).limit(50).all()
    period_count = period_filter.count()

    today_start = datetime.combine(datetime.now(timezone.utc).date(), time.min)
    today_end = datetime.combine(datetime.now(timezone.utc).date(), time.max)
    earnings_total = db.session.query(
        func.coalesce(func.sum(Delivery.delivery_fee), 0)
    ).join(Order, Delivery.order_id == Order.id).filter(
        Delivery.driver_id == g.current_user.id,
        Delivery.status == DeliveryStatus.DELIVERED,
        Order.payment_status == PaymentStatus.PAID).scalar() or Decimal("0")
    earnings_today = db.session.query(
        func.coalesce(func.sum(Delivery.delivery_fee), 0)
    ).join(Order, Delivery.order_id == Order.id).filter(
        Delivery.driver_id == g.current_user.id,
        Delivery.status == DeliveryStatus.DELIVERED,
        Order.payment_status == PaymentStatus.PAID,
        Delivery.delivered_at.between(today_start, today_end)).scalar() or Decimal("0")
    earnings_period = db.session.query(
        func.coalesce(func.sum(Delivery.delivery_fee), 0)
    ).join(Order, Delivery.order_id == Order.id).filter(
        Delivery.driver_id == g.current_user.id,
        Delivery.status == DeliveryStatus.DELIVERED,
        Order.payment_status == PaymentStatus.PAID,
        Delivery.delivered_at.between(period_start, period_end)).scalar() or Decimal("0")

    return jsonify({
        "profile": driver_profile_json(profile),
        "period": {"date_from": date_from, "date_to": date_to},
        "active_deliveries": [
            delivery_json(d, expose_addresses=(
                d.status in {DeliveryStatus.ACCEPTED, DeliveryStatus.PICKED_UP}))
            for d in active
        ],
        "available_deliveries": (
            [delivery_json(d, expose_addresses=False) for d in available]
            if profile.approved and profile.available else []
        ),
        "completed_deliveries": completed_query.count(),
        "history": [delivery_json(d) for d in period_deliveries],
        "earnings": {
            # Dashboard analytics are JSON numbers; ledger/receivable endpoints
            # keep decimal strings to avoid losing precision in financial records.
            "today": float(earnings_today),
            "period": float(earnings_period),
            "total": float(earnings_total),
            "completed_in_period": period_count,
            "average_per_delivery": (
                float(Decimal(earnings_period) / period_count)
                if period_count else 0.0),
        },
    })


@api_bp.get("/driver/deliveries/history")
@require_roles(UserRole.DRIVER)
def driver_delivery_history():
    try:
        period_start, period_end, date_from, date_to = parse_period_args(
            default_days=90)
        limit = min(max(int(request.args.get("limit", 100)), 1), 200)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    rows = (Delivery.query.join(Order, Delivery.order_id == Order.id)
            .filter(Delivery.driver_id == g.current_user.id,
                    Delivery.status == DeliveryStatus.DELIVERED,
                    Order.payment_status == PaymentStatus.PAID,
                    Delivery.delivered_at.between(period_start, period_end))
            .order_by(Delivery.delivered_at.desc()).limit(limit).all())
    total = sum((d.delivery_fee for d in rows), Decimal("0"))
    return jsonify({
        "period": {"date_from": date_from, "date_to": date_to},
        "total_earnings": money(total), "count": len(rows),
        "items": [delivery_json(d) for d in rows],
    })


@api_bp.patch("/driver/status")
@require_roles(UserRole.DRIVER)
def driver_status():
    profile = g.current_user.driver_profile
    if not profile or not profile.approved:
        return jsonify({"error": "motorista não aprovado"}), 403
    data = request.get_json(silent=True) or {}
    has_lat, has_lng = "latitude" in data, "longitude" in data
    if has_lat != has_lng:
        return jsonify({"error": "envie latitude e longitude juntas"}), 400
    if "available" in data:
        profile.available = as_bool(data["available"])
    ranges = {
        "latitude": (Decimal("-90"), Decimal("90"), "current_latitude"),
        "longitude": (Decimal("-180"), Decimal("180"), "current_longitude"),
    }
    for field, (low, high, target) in ranges.items():
        if field not in data:
            continue
        try:
            value = parse_decimal(data[field], field, minimum=low)
        except ValueError:
            return jsonify({"error": f"{field} inválida"}), 400
        if value > high:
            return jsonify({"error": f"{field} fora do intervalo permitido"}), 400
        setattr(profile, target, value)
    db.session.commit()
    return jsonify(driver_profile_json(profile))


@api_bp.post("/driver/deliveries/<int:delivery_id>/accept")
@require_roles(UserRole.DRIVER)
def driver_accept_delivery(delivery_id):
    profile = g.current_user.driver_profile
    if not profile or not profile.approved or not profile.available:
        return jsonify({
            "error": "motorista precisa estar aprovado e disponível"
        }), 403
    active_count = Delivery.query.filter(
        Delivery.driver_id == g.current_user.id,
        Delivery.status.in_([DeliveryStatus.ACCEPTED, DeliveryStatus.PICKED_UP]),
    ).count()
    if active_count > 0:
        return jsonify({
            "error": "conclua a entrega ativa antes de aceitar outra"
        }), 409

    delivery = (db.session.query(Delivery)
                .filter_by(id=delivery_id).with_for_update().first())
    if not delivery:
        return jsonify({"error": "entrega não encontrada"}), 404
    block = _delivery_order_block(delivery)
    if block:
        db.session.rollback()
        return jsonify({"error": block}), 409
    if delivery.driver_id not in (None, g.current_user.id) \
            or delivery.status not in {DeliveryStatus.AWAITING_DRIVER,
                                        DeliveryStatus.ASSIGNED}:
        return jsonify({"error": "entrega indisponível"}), 409
    delivery.driver_id = g.current_user.id
    delivery.status = DeliveryStatus.ACCEPTED
    delivery.accepted_at = utcnow()
    profile.available = False
    Transaction.query.filter_by(
        order_id=delivery.order_id, type=TransactionType.DELIVERY_FEE,
        status=TransactionStatus.PENDING,
    ).update({"beneficiary_id": g.current_user.id}, synchronize_session=False)
    db.session.commit()
    return jsonify(delivery_json(delivery))


@api_bp.patch("/driver/deliveries/<int:delivery_id>")
@require_roles(UserRole.DRIVER)
def driver_update_delivery(delivery_id):
    delivery = (db.session.query(Delivery)
                .filter_by(id=delivery_id, driver_id=g.current_user.id)
                .with_for_update().first())
    if not delivery:
        return jsonify({"error": "entrega não encontrada"}), 404

    new_status = _enum_value((request.get_json(silent=True) or {}).get("status"))
    transitions = {
        _enum_value(DeliveryStatus.ACCEPTED): DeliveryStatus.PICKED_UP,
        _enum_value(DeliveryStatus.PICKED_UP): DeliveryStatus.DELIVERED,
    }
    expected_next = transitions.get(_enum_value(delivery.status))
    if expected_next is None or _enum_value(expected_next) != new_status:
        return jsonify({
            "error": "transição de status inválida",
            "current": _enum_value(delivery.status),
            "requested": new_status,
            "allowed": [_enum_value(v) for v in transitions.values()],
        }), 409

    order = delivery.order
    data = request.get_json(silent=True) or {}
    if new_status == _enum_value(DeliveryStatus.PICKED_UP) \
            and order.status != OrderStatus.READY:
        db.session.rollback()
        return jsonify({
            "error": "pedido ainda não está pronto para coleta (ready)"}), 409
    cash_order = order.payment_method in {PaymentMethod.CASH,
                                          "card_on_delivery"}
    if new_status == _enum_value(DeliveryStatus.DELIVERED) and cash_order \
            and order.payment_status != PaymentStatus.PAID \
            and not as_bool(data.get("cash_received")):
        db.session.rollback()
        return jsonify({
            "error": "confirme o recebimento em dinheiro "
                     "(cash_received=true) para concluir a entrega",
            "code": "cash_confirmation_required",
        }), 409

    now = utcnow()
    delivery.status = expected_next
    try:
        if new_status == _enum_value(DeliveryStatus.PICKED_UP):
            delivery.picked_up_at = now
            _apply_order_transition(
                order, OrderStatus.OUT_FOR_DELIVERY,
                actor_id=g.current_user.id)
        else:
            delivery.delivered_at = now
            _apply_order_transition(
                order, OrderStatus.DELIVERED,
                actor_id=g.current_user.id)
            if cash_order and order.payment_status != PaymentStatus.PAID:
                order.payment_status = PaymentStatus.PAID
                delivery.cash_received_at = now
                delivery.cash_received_by_id = g.current_user.id
                db.session.add(AuditLog(
                    actor_id=g.current_user.id, action="cash.received",
                    entity="order", entity_id=order.id,
                    diff={"amount": str(order.total_amount)},
                    ip=request.remote_addr))
            g.current_user.driver_profile.available = True
    except ValueError as exc:
        db.session.rollback()
        return jsonify({"error": str(exc)}), 409
    db.session.commit()
    return jsonify(delivery_json(delivery))


# ═══════════════════════════════════════════════════════════════
# PROVIDER
# ═══════════════════════════════════════════════════════════════

@api_bp.get("/provider/profile")
@require_roles(UserRole.PROVIDER)
def provider_profile():
    profile = g.current_user.provider_profile
    if not profile:
        return jsonify(_empty_provider_profile(g.current_user.id))
    return jsonify(provider_profile_json(profile))


@api_bp.patch("/provider/profile")
@require_roles(UserRole.PROVIDER)
def provider_update_profile():
    profile = g.current_user.provider_profile
    if not profile:
        profile = ServiceProviderProfile(user_id=g.current_user.id)
        db.session.add(profile)
    data = request.get_json(silent=True) or {}

    for field in ("headline", "bio", "city", "state"):
        if field in data:
            value = data[field]
            setattr(
                profile, field,
                None if value is None else (str(value).strip() or None),
            )

    if data.get("years_experience") is not None:
        try:
            profile.years_experience = _parse_int_field(
                data["years_experience"], "years_experience", minimum=0)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    if data.get("service_radius_km") is not None:
        try:
            profile.service_radius_km = parse_decimal(
                data["service_radius_km"], "service_radius_km",
                minimum=Decimal("0"))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    for field in ("offers_remote", "offers_in_person", "is_available"):
        if field in data:
            setattr(profile, field, as_bool(data[field]))

    db.session.commit()
    return jsonify(provider_profile_json(profile))


@api_bp.get("/provider/dashboard")
@require_roles(UserRole.PROVIDER)
def provider_dashboard():
    services_count = Service.query.filter_by(
        provider_id=g.current_user.id, active=True).count()
    appointments_query = Appointment.query.filter_by(
        provider_id=g.current_user.id)
    pending = appointments_query.filter(
        Appointment.status.in_([AppointmentStatus.PENDING,
                                AppointmentStatus.CONFIRMED])).count()
    completed = appointments_query.filter_by(
        status=AppointmentStatus.COMPLETED).count()
    return jsonify({
        "profile": (provider_profile_json(g.current_user.provider_profile)
                    if g.current_user.provider_profile else None),
        "services_count": services_count,
        "pending_appointments": pending,
        "completed_appointments": completed,
    })


@api_bp.get("/provider/services")
@require_roles(UserRole.PROVIDER)
def provider_services():
    rows = Service.query.filter_by(
        provider_id=g.current_user.id).order_by(Service.title).all()
    return jsonify([service_json(s) for s in rows])


@api_bp.post("/provider/services")
@require_roles(UserRole.PROVIDER)
def provider_create_service():
    data = request.get_json(silent=True) or {}
    title = str(data.get("title") or data.get("name") or "").strip()
    try:
        category_id = int(data["category_id"])
    except (KeyError, TypeError, ValueError):
        category_id = None
    category = db.session.get(Category, category_id) if category_id else None
    pricing_model = str(
        data.get("pricing_model", ServicePricingModel.FIXED)).strip().lower()
    if not title or not category:
        return jsonify({"error": "title/name e category_id são obrigatórios"}), 400
    if pricing_model not in ServicePricingModel.ALL:
        return jsonify({"error": "pricing_model inválido"}), 400
    try:
        price = (parse_decimal(data["price"], "price", minimum=Decimal("0"))
                 if data.get("price") is not None else None)
        hourly_rate = (parse_decimal(data["hourly_rate"], "hourly_rate",
                                     minimum=Decimal("0"))
                       if data.get("hourly_rate") is not None else None)
        visit_fee = parse_decimal(data.get("visit_fee", 0), "visit_fee",
                                  minimum=Decimal("0"))
        duration = _parse_int_field(data.get("duration_minutes", 60),
                                    "duration_minutes", minimum=1)
        min_hours = (_parse_int_field(data["min_hours"], "min_hours", minimum=1)
                     if data.get("min_hours") is not None else None)
    except (TypeError, ValueError) as exc:
        return jsonify({"error": str(exc)}), 400
    if pricing_model == ServicePricingModel.FIXED and price is None:
        return jsonify({
            "error": "price é obrigatório para serviço de preço fixo"
        }), 400
    if pricing_model == ServicePricingModel.HOURLY:
        if hourly_rate is None:
            return jsonify({
                "error": "hourly_rate é obrigatório para serviço por hora"
            }), 400
        if min_hours is None:
            return jsonify({
                "error": "min_hours é obrigatório para serviço por hora"
            }), 400

    service = Service(
        provider_id=g.current_user.id, category_id=category.id,
        title=title, description=data.get("description"),
        image_url=data.get("image_url"), pricing_model=pricing_model,
        price=price, hourly_rate=hourly_rate, min_hours=min_hours,
        visit_fee=visit_fee, duration_minutes=duration,
        modality=data.get("modality", ServiceModality.IN_PERSON),
        active=True,
    )
    db.session.add(service)
    db.session.commit()
    return jsonify(service_json(service)), 201


@api_bp.patch("/provider/services/<int:service_id>")
@require_roles(UserRole.PROVIDER)
def provider_update_service(service_id):
    service = Service.query.filter_by(
        id=service_id, provider_id=g.current_user.id).first()
    if not service:
        return jsonify({"error": "serviço não encontrado"}), 404
    data = request.get_json(silent=True) or {}
    if "title" in data or "name" in data:
        title = str(data.get("title") or data.get("name") or "").strip()
        if not title:
            return jsonify({"error": "título não pode ser vazio"}), 400
        service.title = title
    for field in ("description", "image_url", "modality"):
        if field in data:
            setattr(service, field, data[field])
    for field in ("price", "hourly_rate", "visit_fee"):
        if field in data:
            try:
                setattr(service, field,
                        parse_decimal(data[field], field, minimum=Decimal("0")))
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400
    if "min_hours" in data:
        try:
            service.min_hours = _parse_int_field(
                data["min_hours"], "min_hours", minimum=1)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
    if "active" in data:
        service.active = as_bool(data["active"])
    db.session.commit()
    return jsonify(service_json(service))


@api_bp.get("/provider/appointments")
@require_roles(UserRole.PROVIDER)
def provider_appointments():
    rows = Appointment.query.filter_by(
        provider_id=g.current_user.id
    ).order_by(Appointment.scheduled_at).all()
    return jsonify([{
        "id": a.id, "status": a.status, "scheduled_at": iso_utc(a.scheduled_at),
        "notes": a.notes, "customer": user_json(a.customer),
        "service": service_json(a.service), "order_id": a.order_id,
    } for a in rows])


@api_bp.patch("/provider/appointments/<int:appointment_id>")
@require_roles(UserRole.PROVIDER)
def provider_update_appointment(appointment_id):
    appointment = (db.session.query(Appointment)
                   .filter_by(id=appointment_id, provider_id=g.current_user.id)
                   .with_for_update().first())
    if not appointment:
        return jsonify({"error": "agendamento não encontrado"}), 404
    status = str((request.get_json(silent=True) or {})
                 .get("status", "")).strip().lower()
    if status not in {AppointmentStatus.CONFIRMED, AppointmentStatus.COMPLETED,
                       AppointmentStatus.CANCELLED}:
        return jsonify({"error": "status inválido"}), 400
    if status == appointment.status:
        return jsonify({"id": appointment.id, "status": appointment.status})
    transitions = {
        AppointmentStatus.PENDING: {AppointmentStatus.CONFIRMED,
                                     AppointmentStatus.CANCELLED},
        AppointmentStatus.CONFIRMED: {AppointmentStatus.COMPLETED,
                                       AppointmentStatus.CANCELLED},
    }
    if status not in transitions.get(appointment.status, set()):
        return jsonify({"error": "transição de status inválida"}), 409

    appointment.status = status
    try:
        if status == AppointmentStatus.CONFIRMED:
            _ensure_appointment_order(appointment)
        elif status == AppointmentStatus.COMPLETED:
            _complete_appointment(appointment, g.current_user.id)
        elif status == AppointmentStatus.CANCELLED:
            _cancel_appointment_order(appointment, "cancelado pelo provider",
                                      g.current_user.id)
    except ValueError as exc:
        db.session.rollback()
        return jsonify({"error": str(exc)}), 409
    db.session.commit()
    return jsonify({"id": appointment.id, "status": appointment.status,
                    "order_id": appointment.order_id})


# ═══════════════════════════════════════════════════════════════
# PAGAMENTOS ASAAS (no mesmo blueprint)
# ═══════════════════════════════════════════════════════════════

from ..payments import register_payment_routes  # noqa: E402
register_payment_routes(api_bp)


# ═══════════════════════════════════════════════════════════════
# MEDIA — upload Cloudinary + link no BD
# ═══════════════════════════════════════════════════════════════

def _slugify(text, max_len=140):
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return (s[:max_len] or "asset").strip("-")


def _cloudinary_public_id(asset):
    """Extrai o public_id do Cloudinary a partir da URL salva."""
    if not asset.image_url or "/upload/" not in asset.image_url:
        return None
    tail = asset.image_url.split("/upload/", 1)[1]
    if "/" in tail and tail.split("/", 1)[0].count(",") > 0:
        tail = tail.split("/", 1)[1]
    return tail.rsplit(".", 1)[0]


@api_bp.post("/media/upload")
@require_roles(UserRole.ADMIN, UserRole.MERCHANT, UserRole.PROVIDER)
def media_upload():
    if not current_app.config.get("CLOUDINARY_CLOUD_NAME"):
        return jsonify({"error": "Cloudinary não configurado no servidor"}), 503
    if "file" not in request.files:
        return jsonify({"error": "envie o arquivo no campo 'file' (multipart)"}), 400
    file = request.files["file"]
    if not file.filename:
        return jsonify({"error": "arquivo sem nome"}), 400
    if file.mimetype not in MEDIA_ALLOWED_MIME:
        return jsonify({
            "error": f"tipo não permitido: {file.mimetype}. "
                     f"Aceitos: {', '.join(sorted(MEDIA_ALLOWED_MIME))}"
        }), 415

    raw_name = str(request.form.get("name") or file.filename).strip()[:160]
    category = str(request.form.get("category") or "geral").strip().lower()[:80]
    alt_text = str(request.form.get("alt_text") or "").strip()[:300] or None
    tags_raw = str(request.form.get("tags") or "").strip()
    tags = [t.strip()[:40] for t in tags_raw.split(",") if t.strip()][:20]
    is_default = as_bool(request.form.get("is_default"), False)

    try:
        result = cloudinary.uploader.upload(
            file,
            folder=f"syncroway/{category}",
            resource_type="image",
            allowed_formats=["jpg", "jpeg", "png", "webp", "gif"],
            transformation=[{"width": 1600, "crop": "limit"}],
            overwrite=False,
            unique_filename=True,
            use_filename=False,
        )
    except cloudinary.exceptions.Error as exc:
        current_app.logger.warning("Cloudinary upload falhou: %s", exc)
        return jsonify({"error": f"Cloudinary: {exc}"}), 502
    except Exception:
        current_app.logger.exception("Falha inesperada no upload Cloudinary")
        return jsonify({"error": "falha ao enviar imagem"}), 500

    optimized_url = result["secure_url"].replace("/upload/", "/upload/f_auto,q_auto/")

    base = _slugify(raw_name)
    suffix = result["public_id"].split("/")[-1][-8:]
    slug = f"{base}-{suffix}"

    asset = MediaAsset(
        name=raw_name,
        slug=slug,
        image_url=optimized_url,
        category=category,
        tags=tags,
        alt_text=alt_text,
        source="cloudinary",
        license=None,
        is_default=is_default,
        active=True,
        created_by=g.current_user.id,
    )
    db.session.add(asset)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        asset.slug = f"{base}-{uuid4().hex[:8]}"
        db.session.add(asset)
        db.session.commit()

    return jsonify({
        **asset.to_dict(),
        "public_id": result["public_id"],
        "width": result.get("width"),
        "height": result.get("height"),
        "bytes": result.get("bytes"),
        "format": result.get("format"),
    }), 201


@api_bp.get("/media/assets")
@require_auth
def list_media_assets():
    query = MediaAsset.query.filter_by(active=True)
    if g.current_user.role != UserRole.ADMIN:
        query = query.filter(
            or_(MediaAsset.created_by == g.current_user.id,
                MediaAsset.created_by.is_(None))
        )
    category = str(request.args.get("category") or "").strip().lower()
    if category:
        query = query.filter(MediaAsset.category == category)
    q = str(request.args.get("q") or "").strip()
    if q:
        like = f"%{q}%"
        query = query.filter(or_(MediaAsset.name.ilike(like),
                                 MediaAsset.slug.ilike(like)))
    try:
        query = _apply_pagination(query.order_by(MediaAsset.created_at.desc()))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify([a.to_dict() for a in query.all()])


@api_bp.get("/media/assets/<int:asset_id>")
@require_auth
def get_media_asset(asset_id):
    asset = db.session.get(MediaAsset, asset_id)
    if not asset or not asset.active:
        return jsonify({"error": "asset não encontrado"}), 404
    if (g.current_user.role != UserRole.ADMIN
            and asset.created_by not in (None, g.current_user.id)):
        return jsonify({"error": "acesso negado"}), 403
    return jsonify(asset.to_dict())


@api_bp.patch("/media/assets/<int:asset_id>")
@require_roles(UserRole.ADMIN, UserRole.MERCHANT, UserRole.PROVIDER)
def update_media_asset(asset_id):
    asset = db.session.get(MediaAsset, asset_id)
    if not asset or not asset.active:
        return jsonify({"error": "asset não encontrado"}), 404
    if (g.current_user.role != UserRole.ADMIN
            and asset.created_by != g.current_user.id):
        return jsonify({"error": "acesso negado"}), 403

    data = request.get_json(silent=True) or {}
    if "name" in data:
        name = str(data["name"]).strip()[:160]
        if not name:
            return jsonify({"error": "name não pode ser vazio"}), 400
        asset.name = name
    for field in ("category", "alt_text", "license"):
        if field in data:
            value = data[field]
            asset_value = None if value is None else str(value).strip() or None
            setattr(asset, field, asset_value)
    if "tags" in data and isinstance(data["tags"], list):
        asset.tags = [str(t).strip()[:40] for t in data["tags"] if str(t).strip()][:20]
    if "is_default" in data:
        asset.is_default = as_bool(data["is_default"])
    if "active" in data:
        asset.active = as_bool(data["active"])

    db.session.commit()
    return jsonify(asset.to_dict())


@api_bp.delete("/media/assets/<int:asset_id>")
@require_roles(UserRole.ADMIN, UserRole.MERCHANT, UserRole.PROVIDER)
def delete_media_asset(asset_id):
    asset = db.session.get(MediaAsset, asset_id)
    if not asset or not asset.active:
        return jsonify({"error": "asset não encontrado"}), 404
    if (g.current_user.role != UserRole.ADMIN
            and asset.created_by != g.current_user.id):
        return jsonify({"error": "acesso negado"}), 403

    public_id = _cloudinary_public_id(asset) if asset.source == "cloudinary" else None
    asset.active = False
    db.session.commit()

    if public_id:
        try:
            cloudinary.uploader.destroy(public_id, invalidate=True)
        except Exception:
            current_app.logger.warning(
                "Cloudinary destroy falhou public_id=%s", public_id
            )

    return jsonify({"id": asset.id, "active": False,
                    "message": "asset arquivado"}), 200


@api_bp.post("/media/assets/<int:asset_id>/link")
@require_roles(UserRole.ADMIN, UserRole.MERCHANT, UserRole.PROVIDER)
def link_media_asset(asset_id):
    """Vincula um asset a uma entidade e (opcionalmente) atualiza image_url."""
    asset = db.session.get(MediaAsset, asset_id)
    if not asset or not asset.active:
        return jsonify({"error": "asset não encontrado"}), 404
    if (g.current_user.role != UserRole.ADMIN
            and asset.created_by != g.current_user.id):
        return jsonify({"error": "acesso negado"}), 403

    data = request.get_json(silent=True) or {}
    entity_type = str(data.get("entity_type") or "").strip().lower()
    role = str(data.get("role") or "primary").strip().lower()[:30]
    try:
        entity_id = int(data.get("entity_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "entity_id inválido"}), 400
    if entity_type not in MEDIA_ENTITY_TYPES:
        return jsonify({
            "error": f"entity_type deve ser um de: {', '.join(sorted(MEDIA_ENTITY_TYPES))}"
        }), 400

    entity = None
    if entity_type == "product":
        entity = db.session.get(Product, entity_id)
        if entity and (g.current_user.role != UserRole.ADMIN
                       and entity.store.owner_id != g.current_user.id):
            return jsonify({"error": "acesso negado ao produto"}), 403
    elif entity_type == "store":
        entity = db.session.get(Store, entity_id)
        if entity and (g.current_user.role != UserRole.ADMIN
                       and entity.owner_id != g.current_user.id):
            return jsonify({"error": "acesso negado à loja"}), 403
    elif entity_type == "service":
        entity = db.session.get(Service, entity_id)
        if entity and (g.current_user.role != UserRole.ADMIN
                       and entity.provider_id != g.current_user.id):
            return jsonify({"error": "acesso negado ao serviço"}), 403
    elif entity_type in {"user", "provider"}:
        entity = db.session.get(User, entity_id)
        if entity and (g.current_user.role != UserRole.ADMIN
                       and entity.id != g.current_user.id):
            return jsonify({"error": "acesso negado ao perfil"}), 403
    if not entity:
        return jsonify({"error": f"{entity_type} {entity_id} não encontrado"}), 404

    MediaAssetUsage.query.filter_by(
        entity_type=entity_type, entity_id=entity_id, role=role,
    ).delete(synchronize_session=False)

    usage = MediaAssetUsage(
        asset_id=asset.id, entity_type=entity_type,
        entity_id=entity_id, role=role,
    )
    db.session.add(usage)

    if hasattr(entity, "image_url") and role == "primary":
        entity.image_url = asset.image_url

    db.session.commit()
    return jsonify({
        "asset": asset.to_dict(),
        "linked": {
            "entity_type": entity_type, "entity_id": entity_id, "role": role,
        },
        "entity_image_url": getattr(entity, "image_url", None),
    }), 201


@api_bp.get("/media/assets/<int:asset_id>/usages")
@require_auth
def list_asset_usages(asset_id):
    asset = db.session.get(MediaAsset, asset_id)
    if not asset or not asset.active:
        return jsonify({"error": "asset não encontrado"}), 404
    return jsonify([
        {
            "id": u.id, "entity_type": u.entity_type,
            "entity_id": u.entity_id, "role": u.role,
            "created_at": iso_utc(u.created_at),
        }
        for u in asset.usages
    ])


# ═══════════════════════════════════════════════════════════════
# MEDIA ADMIN — contrato do painel (/admin/media-assets*)
# O frontend admin chama estas rotas; as /media/assets acima seguem
# para lojista/prestador. Aqui o papel é só ADMIN.
# ═══════════════════════════════════════════════════════════════

ADMIN_MEDIA_ENTITY_TYPES = {"product", "service", "store"}


def _valid_image_url(value):
    url = str(value or "").strip()
    return url if url.lower().startswith(("http://", "https://")) else None


def _unique_media_slug(name):
    base = _slugify(name)
    slug, n = base, 2
    while MediaAsset.query.filter_by(slug=slug).first():
        slug = f"{base}-{n}"
        n += 1
    return slug


def _media_entity(entity_type, entity_id):
    model = {"product": Product, "service": Service, "store": Store}[entity_type]
    return db.session.get(model, entity_id)


def _admin_asset_dict(asset):
    return {**asset.to_dict(), "created_by": asset.created_by}


def _propagate_asset_image(asset):
    """Atualiza image_url das entidades vinculadas como imagem principal."""
    for usage in asset.usages:
        if usage.role != "primary" or usage.entity_type not in ADMIN_MEDIA_ENTITY_TYPES:
            continue
        entity = _media_entity(usage.entity_type, usage.entity_id)
        if entity is not None and hasattr(entity, "image_url"):
            entity.image_url = asset.image_url


@api_bp.get("/admin/media-assets")
@require_roles(UserRole.ADMIN)
def admin_list_media_assets():
    query = MediaAsset.query.filter_by(active=True)
    category = str(request.args.get("category") or "").strip().lower()
    if category:
        query = query.filter(MediaAsset.category == category)
    q = str(request.args.get("q") or "").strip()
    if q:
        like = f"%{q}%"
        query = query.filter(or_(MediaAsset.name.ilike(like),
                                 MediaAsset.slug.ilike(like)))
    try:
        query = _apply_pagination(query.order_by(MediaAsset.created_at.desc()))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify([_admin_asset_dict(a) for a in query.all()])


@api_bp.post("/admin/media-assets")
@require_roles(UserRole.ADMIN)
def admin_create_media_asset():
    data = request.get_json(silent=True) or {}
    name = str(data.get("name") or "").strip()[:160]
    if not name:
        return jsonify({"error": "name é obrigatório"}), 400
    image_url = _valid_image_url(data.get("image_url"))
    if not image_url:
        return jsonify({"error": "image_url deve ser uma URL http/https válida"}), 400
    tags = data.get("tags") if isinstance(data.get("tags"), list) else []
    asset = MediaAsset(
        name=name,
        slug=_unique_media_slug(name),
        image_url=image_url,
        category=str(data.get("category") or "geral").strip().lower()[:80] or "geral",
        tags=[str(t).strip()[:40] for t in tags if str(t).strip()][:20],
        alt_text=str(data.get("alt_text") or "").strip()[:300] or None,
        source="external",
        license=str(data.get("license") or "").strip()[:160] or None,
        is_default=as_bool(data.get("is_default"), False),
        active=True,
        created_by=g.current_user.id,
    )
    db.session.add(asset)
    try:
        db.session.commit()
    except IntegrityError:
        # Corrida de slug entre a checagem e o insert: tenta com sufixo único.
        db.session.rollback()
        asset.slug = f"{_slugify(name)}-{uuid4().hex[:8]}"
        db.session.add(asset)
        db.session.commit()
    return jsonify(_admin_asset_dict(asset)), 201


@api_bp.patch("/admin/media-assets/<int:asset_id>")
@require_roles(UserRole.ADMIN)
def admin_update_media_asset(asset_id):
    asset = db.session.get(MediaAsset, asset_id)
    if not asset or not asset.active:
        return jsonify({"error": "asset não encontrado"}), 404
    data = request.get_json(silent=True) or {}
    if "name" in data:
        name = str(data["name"]).strip()[:160]
        if not name:
            return jsonify({"error": "name não pode ser vazio"}), 400
        asset.name = name
    if "image_url" in data:
        image_url = _valid_image_url(data["image_url"])
        if not image_url:
            return jsonify({"error": "image_url deve ser uma URL http/https válida"}), 400
        asset.image_url = image_url
        _propagate_asset_image(asset)
    for field in ("category", "alt_text", "license"):
        if field in data:
            value = data[field]
            setattr(asset, field,
                    None if value is None else str(value).strip() or None)
    if "tags" in data and isinstance(data["tags"], list):
        asset.tags = [str(t).strip()[:40] for t in data["tags"] if str(t).strip()][:20]
    if "is_default" in data:
        asset.is_default = as_bool(data["is_default"])
    if "active" in data:
        asset.active = as_bool(data["active"])
    db.session.commit()
    return jsonify(_admin_asset_dict(asset))


@api_bp.delete("/admin/media-assets/<int:asset_id>")
@require_roles(UserRole.ADMIN)
def admin_delete_media_asset(asset_id):
    asset = db.session.get(MediaAsset, asset_id)
    if not asset or not asset.active:
        return jsonify({"error": "asset não encontrado"}), 404
    # Arquiva (soft delete); não destrói o arquivo no Cloudinary para
    # permitir restauração e não quebrar image_url já propagado.
    asset.active = False
    db.session.commit()
    return jsonify({"id": asset.id, "active": False,
                    "message": "asset arquivado"}), 200


@api_bp.post("/admin/media-assets/<int:asset_id>/usages")
@require_roles(UserRole.ADMIN)
def admin_link_media_asset(asset_id):
    asset = db.session.get(MediaAsset, asset_id)
    if not asset or not asset.active:
        return jsonify({"error": "asset não encontrado"}), 404
    data = request.get_json(silent=True) or {}
    entity_type = str(data.get("entity_type") or "").strip().lower()
    role = str(data.get("role") or "primary").strip().lower()[:30]
    try:
        entity_id = int(data.get("entity_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "entity_id inválido"}), 400
    if entity_type not in ADMIN_MEDIA_ENTITY_TYPES:
        return jsonify({
            "error": f"entity_type deve ser um de: "
                     f"{', '.join(sorted(ADMIN_MEDIA_ENTITY_TYPES))}"
        }), 400
    entity = _media_entity(entity_type, entity_id)
    if not entity:
        return jsonify({"error": f"{entity_type} {entity_id} não encontrado"}), 404

    usage = MediaAssetUsage.query.filter_by(
        entity_type=entity_type, entity_id=entity_id, role=role,
    ).first()
    created = usage is None
    if created:
        usage = MediaAssetUsage(asset_id=asset.id, entity_type=entity_type,
                                entity_id=entity_id, role=role)
        db.session.add(usage)
    else:
        usage.asset_id = asset.id
    if role == "primary" and hasattr(entity, "image_url"):
        entity.image_url = asset.image_url
    db.session.commit()
    return jsonify({
        "id": usage.id,
        "asset_id": asset.id,
        "entity_type": entity_type,
        "entity_id": entity_id,
        "role": role,
        "entity_image_url": getattr(entity, "image_url", None),
        "created_at": iso_utc(usage.created_at),
    }), 201 if created else 200
