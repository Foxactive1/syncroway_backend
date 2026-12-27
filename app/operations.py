"""Order reservation lifecycle and operational commands.

Remote charges never release stock on local timeout alone: overdue charges can
still be paid. Deletion/reconciliation with the gateway is required first.
"""
from datetime import timedelta
import click
from flask import current_app, g, jsonify, request
from sqlalchemy import func, text
from .auth import require_roles
from .extensions import db
from .models import (AsaasCheckoutOrder, AsaasCheckoutPayment, AsaasPayment,
                     DeliveryStatus, Order, OrderStatus, PaymentStatus,
                     Product, TransactionStatus, UserRole)
from .utils import utcnow


# Estados de cobrança que ainda podem ser pagos pelo cliente.
LIVE_CHARGE_STATES = {"creating", "pending", "overdue", "unknown",
                      "gateway_review", "partial_refund_review",
                      "cancel_review"}


def return_stock_and_coupon(order, reason, actor_id=None):
    """Devolve estoque e cupom uma única vez (flags no pedido).

    Caller deve segurar o lock da linha do pedido. Não comita.
    """
    if not order.stock_returned:
        from .api.routes import adjust_stock
        products = db.session.query(Product).filter(
            Product.id.in_([i.product_id for i in order.items if i.product_id])
        ).order_by(Product.id).with_for_update().all()
        product_map = {p.id: p for p in products}
        for item in order.items:
            if item.product_id in product_map:
                adjust_stock(product_map[item.product_id], item.quantity,
                             "return_in", actor_id=actor_id, reason=reason,
                             reference_type="order", reference_id=order.id)
        order.stock_returned = True
    if not order.coupon_returned:
        order.coupon_returned = True
        # used_count subiu 1x por checkout (multi-loja): só devolve quando
        # nenhum pedido vivo resta no mesmo checkout_ref. O limite por
        # usuário é liberado excluindo redemptions de pedidos cancelados
        # em _validate_coupon.
        from .models import Coupon, CouponRedemption
        for redemption in list(order.coupon_redemptions):
            siblings_alive = (
                db.session.query(CouponRedemption.id)
                .join(Order, CouponRedemption.order_id == Order.id)
                .filter(CouponRedemption.checkout_ref == redemption.checkout_ref,
                        CouponRedemption.order_id != order.id,
                        Order.status != OrderStatus.CANCELLED)
                .first()
            )
            if siblings_alive:
                continue
            coupon = (db.session.query(Coupon)
                      .filter_by(id=redemption.coupon_id)
                      .with_for_update().first())
            if coupon and (coupon.used_count or 0) > 0:
                coupon.used_count -= 1


def cancel_order_central(order, reason, actor_id=None, *, collect_charges=False):
    """Cancelamento central (cliente/loja/admin/webhook/expiração).

    Caller segura o lock do pedido; commit é do caller. Retorna a lista de
    external_ids de cobranças vivas para o caller invalidar no Asaas
    (DELETE best-effort) DEPOIS do commit, quando collect_charges=True.
    Levanta ValueError (→409) para pago/entregue/em rota.
    """
    if order.status == OrderStatus.CANCELLED:
        return []
    if order.payment_status != PaymentStatus.PENDING:
        raise ValueError(
            "Pedido pago exige estorno antes do cancelamento; use o "
            "endpoint de estorno do admin")
    if order.status in {OrderStatus.PICKED_UP, OrderStatus.OUT_FOR_DELIVERY,
                        OrderStatus.DELIVERED, OrderStatus.COMPLETED}:
        raise ValueError("Pedido já saiu para entrega ou foi concluído; "
                         "não pode ser cancelado")
    if order.delivery and order.delivery.status in {
        DeliveryStatus.PICKED_UP, DeliveryStatus.DELIVERED,
    }:
        raise ValueError("Entrega já iniciada; contate o suporte")

    charges_to_delete = []
    pay = AsaasPayment.query.filter_by(order_id=order.id).first()
    link = AsaasCheckoutOrder.query.filter_by(order_id=order.id).first()
    if link:
        from .models import AsaasCheckoutPayment
        checkout = db.session.get(AsaasCheckoutPayment, link.checkout_id)
        if checkout and checkout.state in LIVE_CHARGE_STATES:
            siblings = AsaasCheckoutOrder.query.filter_by(
                checkout_id=checkout.id).all()
            alive_siblings = [
                row for row in siblings if row.order_id != order.id
                and (db.session.get(Order, row.order_id) is not None)
                and db.session.get(Order, row.order_id).status
                != OrderStatus.CANCELLED
            ]
            if alive_siblings:
                # A cobrança consolidada cobre os outros pedidos: apagar
                # aqui derrubaria o pagamento deles.
                raise ValueError(
                    "Pedido faz parte de checkout consolidado com outros "
                    "pedidos vivos; cancele o checkout inteiro pelo suporte")
            if collect_charges and checkout.external_id:
                charges_to_delete.append(checkout.external_id)
            checkout.state = "cancelled"
    if pay and pay.state in LIVE_CHARGE_STATES:
        if collect_charges and pay.external_id:
            charges_to_delete.append(pay.external_id)
        pay.state = "cancelled"

    return_stock_and_coupon(order, reason, actor_id)
    order.status = OrderStatus.CANCELLED
    order.cancelled_at = utcnow()
    order.cancellation_reason = str(reason)[:255]
    if order.delivery and order.delivery.status != DeliveryStatus.DELIVERED:
        order.delivery.status = DeliveryStatus.CANCELLED
        order.delivery.cancelled_at = utcnow()
    for tx in order.transactions:
        if tx.status == TransactionStatus.PENDING:
            tx.status = TransactionStatus.FAILED
    return charges_to_delete


def cancel_unpaid_order(order, reason, actor_id=None):
    """Compat: cancelamento sem coleta de cobranças (webhook/expiração)."""
    return cancel_order_central(order, reason, actor_id, collect_charges=False)


def delete_gateway_charges(external_ids):
    """DELETE best-effort pós-commit; falha só loga.

    Se a cobrança sobreviver e for paga, o webhook cai em
    paid_after_cancel_review em vez de ressuscitar o pedido.
    """
    if not external_ids:
        return
    from .payments import _api, GatewayError
    for external_id in external_ids:
        try:
            _api("DELETE", f"/payments/{external_id}")
        except GatewayError as error:
            current_app.logger.warning(
                "Falha ao invalidar cobrança %s no cancelamento: %s",
                external_id, error)


def register_operations(app):
    @app.get(app.config["API_PREFIX"] + "/ready")
    def ready():
        try:
            db.session.execute(text("SELECT 1"))
            # Also verifies migrations have created the business schema.
            db.session.query(Order.id).limit(1).all()
            return jsonify({"status": "ready"})
        except Exception:
            db.session.rollback()
            current_app.logger.exception("Readiness failed")
            return jsonify({"status": "unavailable"}), 503

    @app.post(app.config["API_PREFIX"] + "/orders/<int:order_id>/cancel")
    @require_roles(UserRole.CUSTOMER, UserRole.ADMIN)
    def cancel_order(order_id):
        q = Order.query.filter_by(id=order_id)
        if g.current_user.role != UserRole.ADMIN:
            q = q.filter_by(customer_id=g.current_user.id)
        order = q.with_for_update().first()
        if not order:
            return jsonify({"error": "pedido não encontrado"}), 404
        try:
            charges = cancel_order_central(
                order, "Cancelamento solicitado", g.current_user.id,
                collect_charges=True)
            db.session.commit()
        except ValueError as error:
            db.session.rollback()
            return jsonify({"error": str(error)}), 409
        delete_gateway_charges(charges)
        return jsonify({"id": order.id, "status": order.status})

    @app.post(app.config["API_PREFIX"] + "/admin/orders/<int:order_id>/confirm-offline-payment")
    @require_roles(UserRole.ADMIN)
    def confirm_offline_payment(order_id):
        order = Order.query.filter_by(id=order_id).with_for_update().first()
        if not order:
            return jsonify({"error": "pedido não encontrado"}), 404
        if order.payment_method not in {"cash", "card_on_delivery"} or order.status == OrderStatus.CANCELLED:
            return jsonify({"error": "pedido não aceita confirmação manual"}), 409
        payload = request.get_json(silent=True) or {}
        reference = str(payload.get("reference") or "").strip()
        if not reference or len(reference) > 255:
            return jsonify({"error": "informe comprovante/referência do recebimento"}), 400
        if order.payment_status == PaymentStatus.PENDING:
            from .models import AuditLog
            order.payment_status = PaymentStatus.PAID
            db.session.add(AuditLog(actor_id=g.current_user.id, action="offline_payment",
                                   entity="order", entity_id=order.id,
                                   diff={"reference": reference}, ip=request.remote_addr))
            db.session.commit()
        return jsonify({"id": order.id, "payment_status": order.payment_status})

    @app.cli.command("expire-orders")
    def expire_orders():
        """Expira reservas vencidas liberando estoque/cupom (lote 2).

        Prazos (config): pedido online sem cobrança =
        ORDER_PAYMENT_MINUTES (30); cobrança emitida vencida =
        CHARGE_EXPIRY_HOURS (48, idade da cobrança — ela vence em +1 dia
        e continua pagável vencida, daí a folga); cash pendente =
        CASH_ORDER_EXPIRY_HOURS (24, só status pending e tipo product;
        serviço agendado nunca expira por aqui). Cobrança invalidada no
        Asaas pós-commit; se sobreviver e for paga, webhook cai em
        paid_after_cancel_review. Rodar via cron (docs/lote2).
        """
        now = utcnow()
        charges_to_delete = []
        count = 0

        def _expire(order, reason):
            nonlocal count
            try:
                with db.session.begin_nested():
                    charges = cancel_order_central(
                        order, reason, collect_charges=True)
                charges_to_delete.extend(charges)
                count += 1
            except ValueError:
                pass  # savepoint desfez só este pedido

        # 1) Online sem cobrança emitida.
        deadline = now - timedelta(
            minutes=current_app.config.get("ORDER_PAYMENT_MINUTES", 30))
        # Prazo conta da criação ou da última troca de método (o que
        # for mais recente): cash antigo trocado para pix não expira
        # antes de o cliente gerar a cobrança do novo método.
        candidates = Order.query.filter(
            Order.status == OrderStatus.PENDING,
            Order.payment_status == PaymentStatus.PENDING,
            Order.payment_method.in_(["pix", "card_online"]),
            func.coalesce(Order.payment_method_changed_at,
                          Order.created_at) < deadline,
            ~Order.id.in_(db.session.query(AsaasPayment.order_id)),
            ~Order.id.in_(db.session.query(AsaasCheckoutOrder.order_id)),
        ).order_by(Order.id).with_for_update(skip_locked=True).all()
        for order in candidates:
            _expire(order, "Prazo de pagamento expirado sem cobrança emitida")
        db.session.commit()

        # 2) Cobrança individual vencida além da folga.
        charge_deadline = now - timedelta(
            hours=current_app.config.get("CHARGE_EXPIRY_HOURS", 48))
        overdue = (db.session.query(AsaasPayment)
                   .filter(AsaasPayment.state == "overdue",
                           AsaasPayment.created_at < charge_deadline)
                   .order_by(AsaasPayment.id)
                   .with_for_update(skip_locked=True).all())
        for pay in overdue:
            order = (db.session.query(Order).filter_by(id=pay.order_id)
                     .with_for_update().first())
            if order and order.status == OrderStatus.PENDING \
                    and order.payment_status == PaymentStatus.PENDING:
                _expire(order, "Cobrança vencida expirada; estoque liberado")
        db.session.commit()

        # 3) Checkout consolidado vencido além da folga: cancela o grupo.
        checkouts = (db.session.query(AsaasCheckoutPayment)
                     .filter(AsaasCheckoutPayment.state == "overdue",
                             AsaasCheckoutPayment.created_at < charge_deadline)
                     .order_by(AsaasCheckoutPayment.id)
                     .with_for_update(skip_locked=True).all())
        for checkout in checkouts:
            order_ids = [link.order_id for link in
                         AsaasCheckoutOrder.query
                         .filter_by(checkout_id=checkout.id).all()]
            orders = (db.session.query(Order)
                      .filter(Order.id.in_(order_ids))
                      .order_by(Order.id).with_for_update().all())
            if not orders or any(
                    o.status != OrderStatus.PENDING
                    or o.payment_status != PaymentStatus.PENDING
                    for o in orders):
                continue
            if checkout.external_id:
                charges_to_delete.append(checkout.external_id)
            checkout.state = "cancelled"
            for order in orders:
                _expire(order, "Checkout consolidado vencido expirado")
        db.session.commit()

        # 4) Cash pendente (produto, ainda não confirmado pela loja).
        cash_deadline = now - timedelta(
            hours=current_app.config.get("CASH_ORDER_EXPIRY_HOURS", 24))
        cash_orders = Order.query.filter(
            Order.type == "product",
            Order.status == OrderStatus.PENDING,
            Order.payment_status == PaymentStatus.PENDING,
            Order.payment_method.in_(["cash", "card_on_delivery"]),
            func.coalesce(Order.payment_method_changed_at,
                          Order.created_at) < cash_deadline,
        ).order_by(Order.id).with_for_update(skip_locked=True).all()
        for order in cash_orders:
            _expire(order, "Pedido em dinheiro expirado sem confirmação")
        db.session.commit()

        delete_gateway_charges(charges_to_delete)
        click.echo(f"Reservas expiradas: {count}")

    @app.post(app.config["API_PREFIX"] + "/admin/payments/orders/<int:order_id>/reconcile")
    @require_roles(UserRole.ADMIN)
    def reconcile_payment(order_id):
        from .payments import _api, GatewayError, _public
        from decimal import Decimal
        order = Order.query.filter_by(id=order_id).with_for_update().first()
        pay = AsaasPayment.query.filter_by(order_id=order_id).first()
        if not order or not pay:
            return jsonify({"error": "cobrança não encontrada"}), 404
        payload = request.get_json(silent=True) or {}
        external_id = str(payload.get("external_id") or pay.external_id or "")
        if not external_id.startswith("pay_") or not external_id.replace("_", "").isalnum():
            return jsonify({"error": "external_id inválido"}), 400
        try:
            remote = _api("GET", "/payments/" + external_id)
            if (remote.get("externalReference") != f"sw-order-{order.id}"
                    or Decimal(str(remote.get("value"))) != pay.amount):
                return jsonify({"error": "referência ou valor da cobrança incompatível"}), 409
            pay.external_id = external_id
            status = remote.get("status")
            if status in {"RECEIVED", "CONFIRMED"}:
                # Coerente com webhook/consolidado (lote 2): pedido
                # cancelado pago vai para revisão, não vira paid direto;
                # estornado/chargeback não ressuscita.
                if order.payment_status in {PaymentStatus.REFUNDED,
                                            PaymentStatus.CHARGEBACK}:
                    pay.state = ("chargeback" if order.payment_status
                                 == PaymentStatus.CHARGEBACK else "refunded")
                elif order.status == OrderStatus.CANCELLED:
                    pay.state = "paid_after_cancel_review"
                else:
                    order.payment_status = PaymentStatus.PAID
                    pay.state = "paid"
            elif status == "REFUNDED":
                from .refunds import apply_refund_ledger, cents as _rc
                remaining = _rc(order.total_amount) - _rc(
                    order.refunded_amount or 0)
                if remaining > 0 and order.payment_status == PaymentStatus.PAID:
                    apply_refund_ledger(
                        order, remaining, kind="refund",
                        reference_key=f"refund:reconcile:{pay.id}:{order.id}",
                        actor_id=g.current_user.id,
                        reason="Conciliação administrativa de estorno")
                elif order.payment_status == PaymentStatus.PENDING:
                    order.payment_status = PaymentStatus.REFUNDED
                pay.refunded_amount = pay.amount
                pay.state = "refunded"
            elif remote.get("deleted"):
                pay.state = "cancelled"
                cancel_unpaid_order(order, "Cobrança removida; conciliação administrativa", g.current_user.id)
            elif order.payment_status == PaymentStatus.PENDING and order.status != OrderStatus.CANCELLED:
                pay.state = "overdue" if status == "OVERDUE" else "pending" if status == "PENDING" else "gateway_review"
            db.session.commit()
            return jsonify(_public(pay))
        except (GatewayError, ValueError, TypeError):
            db.session.rollback()
            return jsonify({"error": "Não foi possível conciliar; confira o gateway"}), 502

    @app.post(app.config["API_PREFIX"] + "/admin/payments/orders/<int:order_id>/cancel")
    @require_roles(UserRole.ADMIN)
    def cancel_remote_payment(order_id):
        from .payments import _api, GatewayError
        order = Order.query.filter_by(id=order_id).with_for_update().first()
        pay = AsaasPayment.query.filter_by(order_id=order_id).first()
        if not order or not pay or not pay.external_id:
            return jsonify({"error": "Concilie a cobrança antes de cancelar"}), 409
        if order.payment_status != PaymentStatus.PENDING:
            return jsonify({"error": "Pagamento recebido exige estorno no gateway"}), 409
        try:
            # Fresh remote status protects against a delayed paid webhook.
            remote = _api("GET", "/payments/" + pay.external_id)
            if remote.get("status") not in {"PENDING", "OVERDUE"}:
                return jsonify({"error": "Concilie o status atual antes de cancelar"}), 409
            if not remote.get("deleted"):
                deleted = _api("DELETE", "/payments/" + pay.external_id)
                if not deleted.get("deleted"):
                    raise GatewayError("Remoção não confirmada")
            cancel_unpaid_order(order, "Cobrança cancelada no gateway", g.current_user.id)
            pay.state = "cancelled"
            db.session.commit()
            return jsonify({"id": order.id, "status": order.status})
        except (GatewayError, ValueError):
            db.session.rollback()
            return jsonify({"error": "Cancelamento inconclusivo; concilie antes de repetir"}), 409
