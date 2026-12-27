"""Estorno, chargeback e resolução de estados de revisão (lote 2).

Regras:
- Saldo por pedido (``orders.refunded_amount``) e por cobrança
  (``asaas_payments/asaas_checkout_payments.refunded_amount``); estorno
  parcial valida contra ``total - refunded_amount`` sob lock da linha.
- Timeout/5xx do gateway = inconclusivo: nada é gravado localmente; o
  webhook PAYMENT_REFUNDED/PARTIALLY_REFUNDED reconcilia depois.
- Ledger: lançamento ``refund`` negativo para o cliente + reversão
  proporcional das transações originais (pendente reduz; liquidada gera
  ajuste negativo registrado, nunca apaga o lançamento original).
- Estorno total de pedido não entregue cancela e devolve estoque/cupom
  uma única vez; entregue/concluído mantém o status operacional.
- Cash: registro manual com ator e motivo obrigatórios (sem gateway).
"""
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from uuid import uuid4

from flask import current_app, g, jsonify, request

from .auth import require_roles
from .extensions import db
from .models import (
    AsaasCheckoutOrder, AsaasCheckoutPayment, AsaasPayment, AuditLog,
    DeliveryStatus, Order, OrderStatus, PaymentStatus, Transaction,
    TransactionStatus, TransactionType, UserRole,
)
from .utils import money, utcnow

CENT = Decimal("0.01")
REVIEW_STATES = {
    "gateway_review", "partial_refund_review", "paid_after_cancel_review",
    "unknown", "cancel_review", "chargeback", "chargeback_review",
}
DEAD_CHARGE_STATES = {"overdue", "cancelled", "refused"}


def cents(value):
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)


def _allocate(amount, weights):
    """Rateia ``amount`` proporcional aos pesos, soma exata em centavos
    (maior resto; nunca negativo)."""
    total_weight = sum(weights, Decimal("0"))
    if not weights or total_weight <= 0 or amount <= 0:
        return [Decimal("0.00")] * len(weights)
    raw = [amount * w / total_weight for w in weights]
    shares = [r.quantize(CENT, rounding="ROUND_FLOOR") for r in raw]
    remainder = int((amount - sum(shares, Decimal("0"))) / CENT)
    order = sorted(range(len(weights)),
                   key=lambda i: raw[i] - shares[i], reverse=True)
    for i in order[:remainder]:
        shares[i] += CENT
    return shares


def apply_refund_ledger(order, amount, *, kind="refund", reference_key=None,
                        actor_id=None, reason=None):
    """Aplica ``amount`` de estorno/chargeback ao pedido (sem commit).

    Caller segura o lock do pedido e já validou o saldo. Atualiza
    ``refunded_amount``, ledger e status de pagamento/operacional.
    Retorna a transação de estorno criada.
    """
    amount = cents(amount)
    refund_tx = Transaction(
        order_id=order.id, type=TransactionType.REFUND,
        amount=-amount, beneficiary="customer",
        beneficiary_id=order.customer_id,
        status=TransactionStatus.SETTLED, settled_at=utcnow(),
        reference_type=kind, reference_key=reference_key,
    )
    db.session.add(refund_tx)

    # Reversão proporcional das transações originais ainda positivas.
    originals = [
        tx for tx in order.transactions
        if tx.type != TransactionType.REFUND
        and not tx.reference_type
        and tx.amount and tx.amount > 0
        and tx.status in {TransactionStatus.PENDING,
                          TransactionStatus.SETTLED}
    ]
    shares = _allocate(amount, [cents(tx.amount) for tx in originals])
    for tx, share in zip(originals, shares):
        if share <= 0:
            continue
        share = min(share, cents(tx.amount))
        if tx.status == TransactionStatus.PENDING:
            tx.amount = cents(tx.amount) - share
            if tx.amount <= 0:
                tx.amount = Decimal("0.00")
                tx.status = TransactionStatus.REFUNDED
        else:  # liquidada: débito/ajuste registrado, original intacto
            db.session.add(Transaction(
                order_id=order.id, type=tx.type, amount=-share,
                beneficiary=tx.beneficiary,
                beneficiary_id=tx.beneficiary_id,
                status=TransactionStatus.SETTLED, settled_at=utcnow(),
                reference_type=f"{kind}_adjustment",
            ))

    order.refunded_amount = cents(order.refunded_amount or 0) + amount
    fully = order.refunded_amount >= cents(order.total_amount)
    if kind == "chargeback":
        order.payment_status = PaymentStatus.CHARGEBACK
    elif fully:
        order.payment_status = PaymentStatus.REFUNDED
    # Parcial: mantém PAID; saldo em refunded_amount (ver models).

    if fully and order.status not in {
            OrderStatus.DELIVERED, OrderStatus.COMPLETED,
            OrderStatus.CANCELLED, OrderStatus.PICKED_UP,
            OrderStatus.OUT_FOR_DELIVERY}:
        from .operations import return_stock_and_coupon
        return_stock_and_coupon(
            order, reason or "Estorno total", actor_id)
        order.status = OrderStatus.CANCELLED
        order.cancelled_at = order.cancelled_at or utcnow()
        order.cancellation_reason = (
            reason or "Pedido cancelado por estorno total")[:255]
        if order.delivery and order.delivery.status not in {
                DeliveryStatus.DELIVERED, DeliveryStatus.CANCELLED}:
            order.delivery.status = DeliveryStatus.CANCELLED
            order.delivery.cancelled_at = utcnow()
        for tx in order.transactions:
            if tx.status == TransactionStatus.PENDING:
                tx.status = TransactionStatus.FAILED
    db.session.add(AuditLog(
        actor_id=actor_id, action=f"order.{kind}", entity="order",
        entity_id=order.id,
        diff={"amount": str(amount),
              "refunded_amount": str(order.refunded_amount),
              "reason": reason},
        ip=request.remote_addr if request else None))
    return refund_tx


def _charge_for_order(order):
    """(cobrança, tipo) individual ou consolidada do pedido, ou (None,None).

    Após troca de método podem coexistir a cobrança antiga morta e a
    do método atual: prefere a paga, depois a não-morta — estornar
    pela cobrança cancelada antiga recusaria no gateway.
    """
    candidates = []
    pay = AsaasPayment.query.filter_by(order_id=order.id).first()
    if pay:
        candidates.append((pay, "individual"))
    link = AsaasCheckoutOrder.query.filter_by(order_id=order.id).first()
    if link:
        checkout = db.session.get(AsaasCheckoutPayment, link.checkout_id)
        if checkout:
            candidates.append((checkout, "consolidated"))
    if not candidates:
        return None, None
    for charge, kind in candidates:
        if charge.state in {"paid", "partially_refunded"}:
            return charge, kind
    for charge, kind in candidates:
        if charge.state not in {"cancelled", "refused",
                                "paid_after_cancel_review"}:
            return charge, kind
    return candidates[0]


def _sync_charge_refund_state(charge, orders):
    if charge.refunded_amount >= cents(charge.amount):
        charge.state = "refunded"
    elif charge.refunded_amount > 0:
        charge.state = "partially_refunded"


def register_refund_routes(bp):
    @bp.post("/admin/orders/<int:order_id>/refund")
    @require_roles(UserRole.ADMIN)
    def admin_refund_order(order_id):
        from .payments import GatewayError, _api

        data = request.get_json(silent=True) or {}
        reason = str(data.get("reason") or "").strip() or None
        idem_key = (request.headers.get("Idempotency-Key")
                    or str(data.get("idempotency_key") or "").strip()
                    or None)
        if idem_key:
            existing = Transaction.query.filter_by(
                reference_key=f"refund:{idem_key}").first()
            if existing:
                order = db.session.get(Order, existing.order_id)
                return jsonify(_refund_public(order, existing)), 200

        order = (db.session.query(Order).filter_by(id=order_id)
                 .with_for_update().first())
        if not order:
            return jsonify({"error": "pedido não encontrado"}), 404
        if order.payment_status not in {PaymentStatus.PAID}:
            return jsonify({
                "error": "somente pedido pago pode ser estornado"}), 409
        remaining = cents(order.total_amount) - cents(
            order.refunded_amount or 0)
        if remaining <= 0:
            return jsonify({"error": "pedido já estornado integralmente"}), 409
        raw_amount = data.get("amount")
        try:
            amount = remaining if raw_amount is None else cents(raw_amount)
        except (InvalidOperation, ValueError, TypeError):
            return jsonify({"error": "amount inválido"}), 400
        if amount <= 0 or amount > remaining:
            return jsonify({
                "error": "valor de estorno acima do saldo estornável",
                "refundable_amount": money(remaining)}), 422

        charge, _kind = _charge_for_order(order)
        if charge is not None:
            # Lock da cobrança serializa estornos concorrentes.
            model = type(charge)
            charge = (db.session.query(model).filter_by(id=charge.id)
                      .with_for_update().first())

        if order.payment_method in {"pix", "card_online"}:
            if not current_app.config.get("ASAAS_ENABLED"):
                return jsonify({"error": "gateway não habilitado"}), 503
            if not charge or not charge.external_id:
                return jsonify({
                    "error": "cobrança do gateway não localizada; "
                             "concilie antes de estornar"}), 409
            try:
                _api("POST", f"/payments/{charge.external_id}/refund",
                     {"value": float(amount),
                      "description": (reason or "Estorno SyncroWay")[:500]})
            except GatewayError as error:
                db.session.rollback()
                if error.status is not None and 400 <= error.status < 500:
                    current_app.logger.warning(
                        "Estorno recusado pedido %s HTTP %s: %s",
                        order.id, error.status, error.detail)
                    return jsonify({
                        "error": "gateway recusou o estorno; confira o "
                                 "saldo/prazo da cobrança no Asaas"}), 422
                return jsonify({
                    "error": "estorno inconclusivo no gateway; nada foi "
                             "registrado — aguarde o webhook ou concilie "
                             "antes de repetir",
                    "retryable": False}), 502
        elif order.payment_method in {"cash", "card_on_delivery"}:
            if not reason:
                return jsonify({
                    "error": "estorno em dinheiro exige motivo "
                             "(registro manual com ator)"}), 400
        else:
            return jsonify({"error": "forma de pagamento sem estorno"}), 409

        refund_tx = apply_refund_ledger(
            order, amount, kind="refund",
            reference_key=f"refund:{idem_key}" if idem_key
            else f"refund:{uuid4()}",
            actor_id=g.current_user.id, reason=reason)
        if charge is not None:
            charge.refunded_amount = cents(
                charge.refunded_amount or 0) + amount
            _sync_charge_refund_state(charge, [order])
        db.session.commit()
        return jsonify(_refund_public(order, refund_tx)), 201

    @bp.get("/admin/payments/review")
    @require_roles(UserRole.ADMIN)
    def admin_payment_review_list():
        items = []
        for pay in (AsaasPayment.query
                    .filter(AsaasPayment.state.in_(REVIEW_STATES))
                    .order_by(AsaasPayment.id).all()):
            order = db.session.get(Order, pay.order_id)
            items.append(_review_public("individual", pay, [order]))
        for checkout in (AsaasCheckoutPayment.query
                         .filter(AsaasCheckoutPayment.state.in_(REVIEW_STATES))
                         .order_by(AsaasCheckoutPayment.id).all()):
            orders = [db.session.get(Order, link.order_id) for link in
                      AsaasCheckoutOrder.query
                      .filter_by(checkout_id=checkout.id).all()]
            items.append(_review_public(
                "consolidated", checkout,
                [o for o in orders if o is not None]))
        return jsonify({"items": items, "count": len(items)})

    @bp.post("/admin/payments/review/<kind>/<int:charge_id>/resolve")
    @require_roles(UserRole.ADMIN)
    def admin_payment_review_resolve(kind, charge_id):
        from .operations import cancel_order_central, delete_gateway_charges
        from .payments import GatewayError, _api

        if kind not in {"individual", "consolidated"}:
            return jsonify({"error": "tipo inválido"}), 404
        model = AsaasPayment if kind == "individual" \
            else AsaasCheckoutPayment
        charge = (db.session.query(model).filter_by(id=charge_id)
                  .with_for_update().first())
        if not charge or charge.state not in REVIEW_STATES:
            return jsonify({"error": "cobrança não está em revisão"}), 404
        if kind == "individual":
            order_ids = [charge.order_id]
        else:
            order_ids = [link.order_id for link in
                         AsaasCheckoutOrder.query
                         .filter_by(checkout_id=charge.id).all()]
        orders = (db.session.query(Order)
                  .filter(Order.id.in_(order_ids))
                  .order_by(Order.id).with_for_update().all())
        data = request.get_json(silent=True) or {}
        action = str(data.get("action") or "").strip().lower()
        reason = str(data.get("reason") or "").strip() or None
        charges_to_delete = []

        if action == "confirm_paid":
            try:
                confirmed = cents(data.get("confirmed_amount"))
            except (InvalidOperation, ValueError, TypeError):
                return jsonify({
                    "error": "informe confirmed_amount conferido"}), 400
            if confirmed != cents(charge.amount):
                return jsonify({
                    "error": "valor conferido diverge do valor da cobrança",
                    "charge_amount": money(charge.amount)}), 422
            for order in orders:
                if order.payment_status in {
                        PaymentStatus.REFUNDED, PaymentStatus.CHARGEBACK}:
                    return jsonify({
                        "error": "pedido estornado/chargeback não pode "
                                 "ser confirmado como pago"}), 409
                order.payment_status = PaymentStatus.PAID
            charge.state = "paid_after_cancel_review" if any(
                o.status == OrderStatus.CANCELLED for o in orders) else "paid"
            if charge.state == "paid_after_cancel_review":
                # Pago de pedido cancelado: sai da revisão para o fluxo
                # de estorno (admin estorna pelo endpoint de refund).
                charge.state = "paid"
        elif action == "cancel":
            if any(o.payment_status == PaymentStatus.PAID for o in orders):
                return jsonify({
                    "error": "pedido pago exige estorno, não cancelamento"
                }), 409
            if kind == "consolidated":
                charge.state = "cancelled"
            try:
                for order in orders:
                    charges_to_delete += cancel_order_central(
                        order, reason or "Cancelado na revisão de pagamento",
                        g.current_user.id, collect_charges=True)
            except ValueError as error:
                db.session.rollback()
                return jsonify({"error": str(error)}), 409
            charge.state = "cancelled"
        elif action == "reissue":
            external_id = str(data.get("external_id")
                              or charge.external_id or "")
            if not external_id:
                return jsonify({
                    "error": "sem external_id não há como provar que a "
                             "cobrança antiga não foi paga; concilie antes"
                }), 409
            try:
                remote = _api("GET", f"/payments/{external_id}")
                status = str(remote.get("status") or "").upper()
                if status in {"RECEIVED", "CONFIRMED", "RECEIVED_IN_CASH"}:
                    return jsonify({
                        "error": "cobrança antiga consta paga no gateway; "
                                 "use confirm_paid"}), 409
                if not remote.get("deleted") and status in {
                        "PENDING", "OVERDUE"}:
                    deleted = _api("DELETE", f"/payments/{external_id}")
                    if not deleted.get("deleted"):
                        raise GatewayError("remoção não confirmada")
            except GatewayError:
                db.session.rollback()
                return jsonify({
                    "error": "não foi possível invalidar a cobrança antiga; "
                             "nada foi alterado"}), 502
            if kind == "individual":
                db.session.delete(charge)
            else:
                AsaasCheckoutOrder.query.filter_by(
                    checkout_id=charge.id).delete()
                db.session.delete(charge)
            charge = None
        else:
            return jsonify({
                "error": "action deve ser confirm_paid, cancel ou reissue"
            }), 400

        db.session.add(AuditLog(
            actor_id=g.current_user.id, action="payment.review_resolve",
            entity="asaas_payment" if kind == "individual"
            else "asaas_checkout_payment",
            entity_id=charge_id,
            diff={"action": action, "reason": reason,
                  "order_ids": order_ids},
            ip=request.remote_addr))
        db.session.commit()
        delete_gateway_charges(charges_to_delete)
        return jsonify({
            "ok": True, "action": action,
            "state": charge.state if charge else "reissue_ready",
            "order_ids": order_ids})


def _refund_public(order, refund_tx):
    return {
        "order_id": order.id,
        "payment_status": order.payment_status,
        "status": order.status,
        "refunded_amount": money(order.refunded_amount or 0),
        "refundable_amount": money(
            cents(order.total_amount) - cents(order.refunded_amount or 0)),
        "refund_transaction_id": refund_tx.id if refund_tx else None,
    }


def _review_public(kind, charge, orders):
    return {
        "kind": kind,
        "charge_id": charge.id,
        "external_id": charge.external_id,
        "state": charge.state,
        "amount": money(charge.amount),
        "refunded_amount": money(charge.refunded_amount or 0),
        "orders": [{
            "id": o.id, "code": o.code, "status": o.status,
            "payment_status": o.payment_status,
            "total": money(o.total_amount),
            "refunded_amount": money(o.refunded_amount or 0),
        } for o in orders if o is not None],
    }
