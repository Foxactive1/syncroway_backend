"""Troca de método de pagamento pelo cliente (pix/card_online/cash).

Contrato:
    POST /api/orders/<order_id>/payment-method   (só o dono, CUSTOMER)
    {"payment_method": "pix" | "card_online" | "cash"}
    200 {"payment_method": <novo>, "orders": [<grupo serializado>]}
    400 método inválido · 404 pedido inexistente/alheio (sem vazar)
    409 {"error": <code>, "code": <code>, "message": <pt-BR>} para
        já pago, cancelado/estado não trocável, cobrança paga no
        gateway, cobrança inconclusiva e card_minimum_not_met
        (estruturado, com detalhe por pedido, como no checkout).

Regras de dinheiro:
- Só grupo inteiro do checkout troca, atomicamente, sob lock das
  linhas (pedidos → cobranças individuais → consolidadas, por id).
  Grupo = orders.checkout_ref; legado sem ref cai para o vínculo da
  cobrança consolidada e/ou checkout_ref do cupom; sem nada, o
  próprio pedido. Nunca grupo misto: se um pedido do grupo não pode
  trocar, nenhum troca.
- Cobrança viva (pending/overdue) é verificada no Asaas antes de
  qualquer efeito: constando paga → 409 sem trocar (e o estado local
  é sincronizado como pago). Senão é invalidada best-effort (DELETE)
  e marcada cancelled; se sobreviver e for paga depois, o webhook
  cai em paid_after_cancel_review sem marcar o pedido pago.
- Cobrança inconclusiva (creating/unknown/revisões) bloqueia a troca:
  trocar e gerar outra cobrança arriscaria cobrança dupla.
- Mesmo método no grupo inteiro = 200 idempotente, sem tocar na
  cobrança viva e sem auditoria.
- A troca não cria cobrança: os fluxos existentes geram a do novo
  método (Pix consolidado, cartão individual) sem duplicar — linhas
  cancelled/refused antigas são ignoradas/substituídas por eles.
"""
from flask import current_app, g, jsonify, request

from .auth import require_roles
from .extensions import db
from .models import (
    AsaasCheckoutOrder, AsaasCheckoutPayment, AsaasPayment, AuditLog,
    CouponRedemption, DeliveryStatus, Order, OrderStatus, OrderType,
    PaymentMethod, PaymentStatus, UserRole,
)
from .utils import utcnow

# Cobrança emitida e ainda pagável: verificar/invalidar antes de trocar.
LIVE_CHARGE_STATES = {"pending", "overdue"}
# Dinheiro já movimentado nessa cobrança: troca proibida.
PAID_CHARGE_STATES = {"paid", "partially_refunded"}
# Estado inconclusivo/em revisão: trocar arriscaria cobrança dupla.
REVIEW_CHARGE_STATES = {
    "creating", "unknown", "gateway_review", "partial_refund_review",
    "cancel_review", "chargeback_review", "refunded", "chargeback",
}
# Morta: não bloqueia nem precisa invalidar (cancelled/refused são
# substituídas pelos fluxos de criação; paid_after_cancel_review é a
# revisão do dinheiro da cobrança antiga, resolvida pelo admin).
DEAD_CHARGE_STATES = {"cancelled", "refused", "paid_after_cancel_review"}

REMOTE_PAID_STATUSES = {"RECEIVED", "CONFIRMED", "RECEIVED_IN_CASH"}


def _error(code, message, status, **extra):
    return jsonify({"error": code, "code": code, "message": message,
                    **extra}), status


def _discover_group_ids(target):
    """IDs do grupo do checkout do pedido (só pedidos do mesmo dono)."""
    ids = {target.id}
    if target.checkout_ref:
        ids.update(
            row_id for (row_id,) in db.session.query(Order.id).filter(
                Order.checkout_ref == target.checkout_ref,
                Order.customer_id == target.customer_id,
            ).all()
        )
    # Legado: vínculo da cobrança consolidada define o grupo.
    link = AsaasCheckoutOrder.query.filter_by(order_id=target.id).first()
    if link:
        checkout = db.session.get(AsaasCheckoutPayment, link.checkout_id)
        if checkout and checkout.customer_id == target.customer_id:
            ids.update(
                row_id for (row_id,) in db.session.query(
                    AsaasCheckoutOrder.order_id
                ).join(Order, Order.id == AsaasCheckoutOrder.order_id)
                .filter(
                    AsaasCheckoutOrder.checkout_id == checkout.id,
                    Order.customer_id == target.customer_id,
                ).all()
            )
    # Legado: checkout_ref compartilhado nas linhas de cupom.
    refs = {
        ref for (ref,) in db.session.query(CouponRedemption.checkout_ref)
        .filter_by(order_id=target.id).all()
    }
    if refs:
        ids.update(
            row_id for (row_id,) in db.session.query(
                CouponRedemption.order_id
            ).join(Order, Order.id == CouponRedemption.order_id)
            .filter(
                CouponRedemption.checkout_ref.in_(refs),
                Order.customer_id == target.customer_id,
            ).all()
        )
    return sorted(ids)


def _lock_group(target):
    """Trava os pedidos do grupo em ordem de id (re-descobre sob lock)."""
    ids = _discover_group_ids(target)
    orders = []
    for _ in range(3):
        orders = (db.session.query(Order)
                  .filter(Order.id.in_(ids),
                          Order.customer_id == target.customer_id)
                  .order_by(Order.id).with_for_update().all())
        locked_target = next((o for o in orders if o.id == target.id), None)
        if locked_target is None:
            return []
        expanded = _discover_group_ids(locked_target)
        if set(expanded) <= set(ids):
            return orders
        ids = sorted(set(ids) | set(expanded))
    return (db.session.query(Order)
            .filter(Order.id.in_(ids),
                    Order.customer_id == target.customer_id)
            .order_by(Order.id).with_for_update().all())


def _not_exchangeable(order):
    """(code, message) se o pedido não pode trocar, senão None."""
    if order.payment_status == PaymentStatus.PAID:
        return ("already_paid",
                "Pedido já pago; não é possível trocar a forma de "
                "pagamento.")
    if order.status == OrderStatus.CANCELLED:
        return ("order_cancelled",
                "Pedido cancelado; não é possível trocar a forma de "
                "pagamento.")
    if order.type != OrderType.PRODUCT \
            or order.status != OrderStatus.PENDING \
            or order.payment_status != PaymentStatus.PENDING \
            or (order.delivery and order.delivery.status in {
                DeliveryStatus.PICKED_UP, DeliveryStatus.DELIVERED}):
        return ("order_not_exchangeable",
                "Pedido não está pendente de pagamento; a forma de "
                "pagamento não pode mais ser trocada.")
    return None


def register_payment_method_routes(bp):
    @bp.post("/orders/<int:order_id>/payment-method")
    @require_roles(UserRole.CUSTOMER)
    def change_payment_method(order_id):
        from . import payments
        from .api.routes import order_summary_json

        data = request.get_json(silent=True) or {}
        raw_method = data.get("payment_method")
        new_method = (raw_method.strip().lower()
                      if isinstance(raw_method, str) else "")
        if new_method not in PaymentMethod.ALL:
            return _error(
                "invalid_payment_method",
                "Forma de pagamento inválida; informe pix, card_online "
                "ou cash.", 400)

        # IDOR: pedido alheio responde igual a inexistente.
        target = Order.query.filter_by(
            id=order_id, customer_id=g.current_user.id).first()
        if not target:
            return _error("order_not_found", "Pedido não encontrado.", 404)

        orders = _lock_group(target)
        if not orders:
            db.session.rollback()
            return _error("order_not_found", "Pedido não encontrado.", 404)
        order_ids = [order.id for order in orders]

        # Estado do grupo inteiro antes de qualquer efeito; o erro do
        # pedido alvo tem prioridade na resposta.
        for order in sorted(orders, key=lambda o: o.id != order_id):
            blocked = _not_exchangeable(order)
            if blocked:
                db.session.rollback()
                return _error(blocked[0], blocked[1], 409)

        previous_methods = {order.id: order.payment_method
                            for order in orders}

        # Mesmo método no grupo inteiro: idempotente, sem efeitos.
        if all(method == new_method for method in previous_methods.values()):
            db.session.rollback()
            return jsonify({
                "payment_method": new_method,
                "orders": [order_summary_json(order) for order in orders],
            }), 200

        # Mínimo do cartão por pedido antes de qualquer efeito/gateway.
        if new_method == PaymentMethod.CARD_ONLINE:
            pairs = [(order, payments._store_order(order))
                     for order in orders]
            minimum_error = payments.card_minimum_errors(pairs)
            if minimum_error:
                db.session.rollback()
                return _error(
                    "card_minimum_not_met", minimum_error["error"], 409,
                    minimum_amount=minimum_error["minimum_amount"],
                    orders=minimum_error["orders"])

        # Cobranças do grupo sob lock (individuais, depois consolidadas,
        # sempre em ordem de id).
        individual = (db.session.query(AsaasPayment)
                      .filter(AsaasPayment.order_id.in_(order_ids))
                      .order_by(AsaasPayment.id).with_for_update().all())
        checkout_ids = sorted({
            link.checkout_id for link in AsaasCheckoutOrder.query.filter(
                AsaasCheckoutOrder.order_id.in_(order_ids)).all()
        })
        consolidated = []
        if checkout_ids:
            consolidated = (db.session.query(AsaasCheckoutPayment)
                            .filter(AsaasCheckoutPayment.id.in_(checkout_ids))
                            .order_by(AsaasCheckoutPayment.id)
                            .with_for_update().all())
        charges = (
            [("individual", charge, [charge.order_id])
             for charge in individual]
            + [("consolidated", charge, order_ids)
               for charge in consolidated]
        )

        live = []
        for kind, charge, charge_order_ids in charges:
            if charge.state in DEAD_CHARGE_STATES:
                continue
            if charge.state in PAID_CHARGE_STATES:
                db.session.rollback()
                return _error(
                    "charge_already_paid",
                    "A cobrança atual já consta paga; atualize o pedido "
                    "antes de tentar trocar a forma de pagamento.", 409)
            if charge.state in REVIEW_CHARGE_STATES \
                    or charge.state not in LIVE_CHARGE_STATES \
                    or not charge.external_id:
                db.session.rollback()
                return _error(
                    "charge_state_review",
                    "A cobrança atual está em conciliação; aguarde a "
                    "confirmação antes de trocar a forma de pagamento.",
                    409)
            live.append({"kind": kind, "charge": charge,
                         "order_ids": charge_order_ids,
                         "remote_deleted": False})

        # Fase 1 — verificar todas as cobranças vivas no gateway antes
        # de invalidar qualquer uma: se alguma consta paga, nada troca
        # e nenhuma é apagada.
        paid_at_gateway = []
        for entry in live:
            charge = entry["charge"]
            try:
                remote = payments._api(
                    "GET", f"/payments/{charge.external_id}")
            except payments.GatewayError as error:
                # "Quando possível": sem verificação, a invalidação
                # best-effort + revisão no webhook protegem o dinheiro.
                current_app.logger.warning(
                    "Troca de método: sem verificar cobrança %s no "
                    "gateway: %s", charge.external_id, error)
                continue
            if str(remote.get("status") or "").upper() \
                    in REMOTE_PAID_STATUSES:
                paid_at_gateway.append((entry, remote))
            elif remote.get("deleted"):
                entry["remote_deleted"] = True

        if paid_at_gateway:
            # Sincroniza o que o gateway provou (como o /refresh):
            # cobrança paga marca os pedidos pagos; valor divergente
            # vai para revisão. O método NÃO troca.
            orders_by_id = {order.id: order for order in orders}
            for entry, remote in paid_at_gateway:
                charge = entry["charge"]
                try:
                    remote_value = payments._cents(remote.get("value"))
                except Exception:
                    remote_value = None
                if remote_value != payments._cents(charge.amount):
                    charge.state = "gateway_review"
                    continue
                charge.state = "paid"
                for paid_order_id in entry["order_ids"]:
                    paid_order = orders_by_id.get(paid_order_id)
                    if paid_order and paid_order.payment_status \
                            == PaymentStatus.PENDING:
                        paid_order.payment_status = PaymentStatus.PAID
            db.session.commit()
            return _error(
                "charge_already_paid",
                "A cobrança atual já consta paga no gateway; o pedido "
                "foi atualizado e a forma de pagamento não foi trocada.",
                409)

        # Fase 2 — invalidar best-effort e marcar cancelada. Falha no
        # DELETE não impede a troca: se a cobrança antiga sobreviver e
        # for paga, o webhook cai em paid_after_cancel_review.
        invalidated = []
        for entry in live:
            charge = entry["charge"]
            remote_deleted = entry["remote_deleted"]
            if not remote_deleted:
                try:
                    deleted = payments._api(
                        "DELETE", f"/payments/{charge.external_id}")
                    remote_deleted = bool(deleted.get("deleted"))
                    if not remote_deleted:
                        current_app.logger.warning(
                            "Troca de método: remoção da cobrança %s não "
                            "confirmada pelo gateway", charge.external_id)
                except payments.GatewayError as error:
                    current_app.logger.warning(
                        "Troca de método: falha ao invalidar cobrança "
                        "%s: %s", charge.external_id, error)
            charge.state = "cancelled"
            invalidated.append({
                "kind": entry["kind"],
                "charge_id": charge.id,
                "external_id": charge.external_id,
                "remote_deleted": remote_deleted,
            })

        changed_at = utcnow()
        for order in orders:
            order.payment_method = new_method
            order.payment_method_changed_at = changed_at
        diff = {
            "previous_payment_methods": {
                str(order_id_): method
                for order_id_, method in previous_methods.items()
            },
            "new_payment_method": new_method,
            "order_ids": order_ids,
            "invalidated_charges": invalidated,
        }
        for order in orders:
            db.session.add(AuditLog(
                actor_id=g.current_user.id,
                action="order.payment_method_changed",
                entity="order", entity_id=order.id,
                diff=diff, ip=request.remote_addr))
        db.session.commit()

        return jsonify({
            "payment_method": new_method,
            "orders": [order_summary_json(order) for order in orders],
        }), 200
