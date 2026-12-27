"""Consolidated Asaas PIX checkout for one customer and multiple marketplace orders.

The local checkout is durable before the remote gateway call. Ambiguous gateway
timeouts are never retried automatically, preventing duplicate charges.
"""
from decimal import Decimal, ROUND_HALF_UP
from flask import current_app, g, jsonify, request
from sqlalchemy.exc import IntegrityError

from .auth import require_roles
from .extensions import db
from .models import (
    AsaasCheckoutOrder, AsaasCheckoutPayment, AsaasCustomer,
    AsaasPayment, AsaasRecipientWallet, AuditLog, Order, OrderStatus,
    PaymentStatus, UserRole,
)
from .utils import money


CENT = Decimal("0.01")
STORE_RATE = Decimal("0.88")


def _cents(value):
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)


def _fixed_store_payout(subtotal):
    return _cents(_cents(subtotal) * STORE_RATE)


def _checkout_public(checkout):
    allocations = AsaasCheckoutOrder.query.filter_by(
        checkout_id=checkout.id
    ).all()
    stores_total = sum((row.store_payout for row in allocations), Decimal("0.00"))
    platform_total = sum(
        (row.platform_commission for row in allocations), Decimal("0.00")
    )
    delivery_total = sum((row.delivery_fee for row in allocations), Decimal("0.00"))
    return {
        "id": checkout.id,
        "state": checkout.state,
        "billing_type": checkout.billing_type,
        "amount": money(checkout.amount),
        "refunded_amount": money(checkout.refunded_amount or 0),
        "invoice_url": checkout.invoice_url,
        "allocation": {
            "stores_total": money(stores_total),
            "platform_total": money(platform_total),
            "delivery_total": money(delivery_total),
        },
    }


def register_consolidated_payment_routes(bp):
    @bp.post("/payments/checkouts")
    @require_roles(UserRole.CUSTOMER)
    def create_consolidated_checkout():
        if not current_app.config.get("ASAAS_ENABLED"):
            return jsonify({"error": "gateway não habilitado"}), 503

        payload = request.get_json(silent=True) or {}
        raw_ids = payload.get("order_ids")
        if not isinstance(raw_ids, list) or not raw_ids or len(raw_ids) > 20:
            return jsonify({"error": "informe entre 1 e 20 pedidos"}), 400
        if any(
            isinstance(value, bool) or not str(value).isdigit()
            for value in raw_ids
        ):
            return jsonify({"error": "order_ids inválidos"}), 400
        order_ids = list(dict.fromkeys(int(value) for value in raw_ids))
        if len(order_ids) != len(raw_ids) or any(value <= 0 for value in order_ids):
            return jsonify({"error": "order_ids inválidos ou duplicados"}), 400

        # Retry of the same request returns the already-created durable
        # checkout — exceto checkout morto (vencido/cancelado/recusado),
        # que é substituído por reemissão (lote 2) em vez de devolvido.
        existing_links = AsaasCheckoutOrder.query.filter(
            AsaasCheckoutOrder.order_id.in_(order_ids)
        ).all()
        if existing_links:
            checkout_ids = {row.checkout_id for row in existing_links}
            if len(checkout_ids) == 1:
                existing = db.session.get(AsaasCheckoutPayment, next(iter(checkout_ids)))
                complete_ids = {
                    row.order_id for row in AsaasCheckoutOrder.query.filter_by(
                        checkout_id=existing.id
                    ).all()
                } if existing else set()
                if (existing and existing.customer_id == g.current_user.id
                        and complete_ids == set(order_ids)):
                    if existing.state not in {"overdue", "cancelled",
                                              "refused",
                                              "paid_after_cancel_review"}:
                        return jsonify(_checkout_public(existing)), 200
                    if existing.state == "overdue" and existing.external_id:
                        from .payments import GatewayError, _api
                        try:
                            remote = _api(
                                "GET", f"/payments/{existing.external_id}")
                            if str(remote.get("status") or "").upper() in {
                                    "RECEIVED", "CONFIRMED",
                                    "RECEIVED_IN_CASH"}:
                                return jsonify({
                                    "error": "checkout anterior consta "
                                             "pago; atualize os pedidos"
                                }), 409
                            if not remote.get("deleted"):
                                deleted = _api(
                                    "DELETE",
                                    f"/payments/{existing.external_id}")
                                if not deleted.get("deleted"):
                                    raise GatewayError(
                                        "remoção não confirmada")
                        except GatewayError:
                            db.session.rollback()
                            return jsonify({
                                "error": "não foi possível invalidar o "
                                         "checkout vencido; tente novamente"
                            }), 502
                    if existing.state == "paid_after_cancel_review":
                        # Dinheiro da cobrança antiga em revisão: a
                        # linha sai para o novo checkout, a trilha fica.
                        db.session.add(AuditLog(
                            actor_id=g.current_user.id,
                            action="payment.review_charge_superseded",
                            entity="asaas_checkout_payment",
                            entity_id=existing.id,
                            diff={"external_id": existing.external_id,
                                  "amount": str(existing.amount),
                                  "order_ids": sorted(complete_ids)},
                            ip=request.remote_addr))
                    AsaasCheckoutOrder.query.filter_by(
                        checkout_id=existing.id).delete()
                    db.session.delete(existing)
                    db.session.flush()
                else:
                    return jsonify({"error": "um ou mais pedidos já estão vinculados a outro checkout"}), 409
            else:
                return jsonify({"error": "um ou mais pedidos já estão vinculados a outro checkout"}), 409

        orders = (
            Order.query.filter(
                Order.id.in_(order_ids),
                Order.customer_id == g.current_user.id,
            ).order_by(Order.id).with_for_update().all()
        )
        if len(orders) != len(order_ids):
            return jsonify({"error": "pedido não encontrado"}), 404

        # Recheck after acquiring order locks to close the concurrent-submit race.
        existing_links = AsaasCheckoutOrder.query.filter(
            AsaasCheckoutOrder.order_id.in_(order_ids)
        ).all()
        if existing_links:
            checkout_ids = {row.checkout_id for row in existing_links}
            linked_ids = {row.order_id for row in existing_links}
            if len(checkout_ids) == 1:
                existing = db.session.get(AsaasCheckoutPayment, next(iter(checkout_ids)))
                complete_ids = {
                    row.order_id for row in AsaasCheckoutOrder.query.filter_by(
                        checkout_id=existing.id
                    ).all()
                } if existing else set()
                if (existing and existing.customer_id == g.current_user.id
                        and complete_ids == set(order_ids)):
                    return jsonify(_checkout_public(existing)), 200
            return jsonify({"error": "um ou mais pedidos já estão vinculados a outro checkout"}), 409
        if any(order.payment_status != PaymentStatus.PENDING
               or order.status != OrderStatus.PENDING
               or order.payment_method != "pix"
               or order.total_amount <= Decimal("0.00")
               for order in orders):
            return jsonify({"error": "todos os pedidos devem estar pendentes e usar Pix"}), 409
        # Cobrança individual morta (invalidada numa troca de método)
        # não bloqueia o consolidado do novo método — a linha fica para
        # o webhook tardio cair em revisão. Viva/inconclusiva bloqueia:
        # seria cobrança dupla para o mesmo pedido.
        if any(
            (pay := AsaasPayment.query.filter_by(order_id=order.id).first())
            and pay.state not in {"cancelled", "refused",
                                  "paid_after_cancel_review"}
            for order in orders
        ):
            return jsonify({"error": "pedido já possui cobrança individual; solicite conciliação"}), 409

        digits = "".join(
            char for char in str(payload.get("cpf_cnpj") or "") if char.isdigit()
        )
        customer_record = AsaasCustomer.query.filter_by(
            user_id=g.current_user.id
        ).first()
        if not customer_record and len(digits) not in (11, 14):
            return jsonify({"error": "CPF/CNPJ do pagador é necessário na primeira cobrança"}), 400

        # Correção 3: respeitar ASAAS_SPLIT_ENABLED igual ao fluxo individual.
        split_on = bool(current_app.config.get("ASAAS_SPLIT_ENABLED"))
        allocations = []
        splits_by_wallet = {}
        amount = Decimal("0.00")
        for order in orders:
            from .payments import _store_order
            store = _store_order(order)
            if not store:
                return jsonify({"error": f"pedido {order.id} sem loja única"}), 409
            wallet = None
            if split_on:
                wallet = AsaasRecipientWallet.query.filter_by(
                    store_id=store.id, enabled=True
                ).first()
                if not wallet:
                    return jsonify({"error": f"loja {store.id} sem carteira Asaas verificada"}), 409

            subtotal = _cents(order.subtotal)
            payout = _fixed_store_payout(subtotal)
            commission = _cents(subtotal - payout)
            delivery_fee = _cents(order.delivery_fee or 0)
            if payout < 0 or commission < 0:
                return jsonify({"error": "rateio financeiro inválido"}), 409
            allocations.append({
                "order": order, "store": store, "wallet": wallet,
                "subtotal": subtotal, "payout": payout,
                "commission": commission, "delivery_fee": delivery_fee,
            })
            if split_on and wallet:
                splits_by_wallet[wallet.wallet_id] = _cents(
                    splits_by_wallet.get(wallet.wallet_id, Decimal("0.00")) + payout
                )
            amount += _cents(order.total_amount)

        if amount <= 0 or sum(splits_by_wallet.values(), Decimal("0.00")) > amount:
            return jsonify({"error": "total ou rateio do checkout inválido"}), 409

        checkout = AsaasCheckoutPayment(
            customer_id=g.current_user.id,
            amount=_cents(amount),
            billing_type="PIX",
            state="creating",
            split_enabled=bool(split_on and splits_by_wallet),
        )
        db.session.add(checkout)
        db.session.flush()
        for allocation in allocations:
            db.session.add(AsaasCheckoutOrder(
                checkout_id=checkout.id,
                order_id=allocation["order"].id,
                store_id=allocation["store"].id,
                store_subtotal=allocation["subtotal"],
                store_payout=allocation["payout"],
                platform_commission=allocation["commission"],
                delivery_fee=allocation["delivery_fee"],
            ))
        # Commit local reservation before the external call. Never blindly retry
        # an ambiguous remote timeout: reconciliation must happen first.
        db.session.commit()

        try:
            from . import payments
            customer_id = payments._customer_id(g.current_user, digits)
            split = [
                {"walletId": wallet_id, "fixedValue": float(value)}
                for wallet_id, value in sorted(splits_by_wallet.items())
                if value > 0
            ]
            body = {
                "customer": customer_id,
                "billingType": "PIX",
                "value": float(checkout.amount),
                "dueDate": (payments.date.today() + payments.timedelta(days=1)).isoformat(),
                "description": f"SyncroWay checkout {checkout.id}"[:500],
                "externalReference": f"sw-checkout-{checkout.id}",
            }
            if split_on and split:
                body["split"] = split
            remote = payments._api("POST", "/payments", body)
            checkout.external_id = remote["id"]
            checkout.invoice_url = remote.get("invoiceUrl")
            checkout.state = "pending"
            db.session.commit()
            return jsonify(_checkout_public(checkout)), 201
        except Exception as error:
            # Correção 2: recusa definitiva 4xx libera os pedidos para nova
            # tentativa; timeout/5xx/outros mantêm unknown p/ conciliação.
            from .payments import GatewayError
            status = getattr(error, "status", None)
            if isinstance(error, GatewayError) and status is not None \
                    and 400 <= status < 500:
                checkout_id = checkout.id
                AsaasCheckoutOrder.query.filter_by(
                    checkout_id=checkout_id).delete()
                db.session.delete(checkout)
                db.session.commit()
                current_app.logger.warning(
                    "Checkout Asaas recusado id=%s HTTP %s: %s",
                    checkout_id, status, error)
                return jsonify({
                    "error": "cobrança recusada pelo gateway; "
                             "confira os dados e tente novamente"
                }), 422
            checkout.state = "unknown"
            checkout.error = "gateway-error"
            db.session.commit()
            current_app.logger.warning(
                "Checkout Asaas inconclusivo id=%s: %s", checkout.id, error
            )
            return jsonify({
                "error": "checkout inconclusivo; concilie no Asaas antes de tentar novamente"
            }), 502

    @bp.post("/admin/payments/checkouts/<int:checkout_id>/reconcile")
    @require_roles(UserRole.ADMIN)
    def reconcile_consolidated_checkout(checkout_id):
        from decimal import Decimal
        from .payments import _api, GatewayError
        from .operations import cancel_unpaid_order

        checkout = db.session.get(AsaasCheckoutPayment, checkout_id)
        if not checkout:
            return jsonify({"error": "checkout não encontrado"}), 404
        data = request.get_json(silent=True) or {}
        external_id = str(data.get("external_id") or checkout.external_id or "")
        if not external_id.startswith("pay_") or not external_id.replace("_", "").isalnum():
            return jsonify({"error": "external_id inválido"}), 400
        try:
            remote = _api("GET", "/payments/" + external_id)
            if (remote.get("externalReference") != f"sw-checkout-{checkout.id}"
                    or Decimal(str(remote.get("value"))) != checkout.amount):
                return jsonify({"error": "referência ou valor incompatível com o checkout"}), 409
            checkout.external_id = external_id
            checkout.invoice_url = remote.get("invoiceUrl") or checkout.invoice_url
            links = AsaasCheckoutOrder.query.filter_by(checkout_id=checkout.id).all()
            orders = [db.session.get(Order, link.order_id) for link in links]
            orders = [order for order in orders if order is not None]
            status = remote.get("status")
            if status in {"RECEIVED", "CONFIRMED"}:
                cancelled_order_found = False
                refunded_order_found = False
                for order in orders:
                    if order.payment_status == PaymentStatus.REFUNDED:
                        refunded_order_found = True
                    elif order.status == OrderStatus.CANCELLED:
                        cancelled_order_found = True
                    else:
                        order.payment_status = PaymentStatus.PAID
                checkout.state = (
                    "refunded" if refunded_order_found
                    else "paid_after_cancel_review" if cancelled_order_found
                    else "paid"
                )
            elif status == "REFUNDED":
                from .refunds import apply_refund_ledger, cents as _rc
                for order in orders:
                    remaining = _rc(order.total_amount) - _rc(
                        order.refunded_amount or 0)
                    if remaining > 0 and order.payment_status == \
                            PaymentStatus.PAID:
                        apply_refund_ledger(
                            order, remaining, kind="refund",
                            reference_key=f"refund:reconcile:{checkout.id}:{order.id}",
                            actor_id=g.current_user.id,
                            reason="Conciliação administrativa de estorno")
                    elif order.payment_status == PaymentStatus.PENDING:
                        order.payment_status = PaymentStatus.REFUNDED
                checkout.refunded_amount = checkout.amount
                checkout.state = "refunded"
            elif remote.get("deleted"):
                for order in orders:
                    if order.payment_status == PaymentStatus.PENDING:
                        cancel_unpaid_order(
                            order, "Cobrança consolidada removida após conciliação administrativa",
                            g.current_user.id,
                        )
                checkout.state = "cancelled"
            elif status == "OVERDUE":
                checkout.state = "overdue"
            elif status == "PENDING":
                checkout.state = "pending"
            else:
                checkout.state = "gateway_review"
            db.session.commit()
            return jsonify(_checkout_public(checkout))
        except (GatewayError, ValueError, TypeError):
            db.session.rollback()
            return jsonify({"error": "não foi possível conciliar o checkout no Asaas"}), 502

    @bp.post("/admin/payments/checkouts/<int:checkout_id>/cancel")
    @require_roles(UserRole.ADMIN)
    def cancel_consolidated_checkout(checkout_id):
        from .payments import _api, GatewayError
        from .operations import cancel_unpaid_order

        checkout = db.session.get(AsaasCheckoutPayment, checkout_id)
        if not checkout or not checkout.external_id:
            return jsonify({"error": "concilie o checkout antes de cancelar"}), 409
        if checkout.state not in {"pending", "overdue"}:
            return jsonify({"error": "checkout não está em estado cancelável"}), 409
        try:
            remote = _api("GET", "/payments/" + checkout.external_id)
            if (remote.get("externalReference") != f"sw-checkout-{checkout.id}"
                    or _cents(remote.get("value")) != checkout.amount):
                return jsonify({"error": "referência ou valor incompatível"}), 409
            if remote.get("status") not in {"PENDING", "OVERDUE"}:
                return jsonify({"error": "pagamento não está pendente no gateway"}), 409
            if not remote.get("deleted"):
                result = _api("DELETE", "/payments/" + checkout.external_id)
                if not result.get("deleted"):
                    raise GatewayError("remoção não confirmada")
            links = AsaasCheckoutOrder.query.filter_by(checkout_id=checkout.id).all()
            for link in links:
                order = db.session.get(Order, link.order_id)
                if order and order.payment_status == PaymentStatus.PENDING:
                    cancel_unpaid_order(
                        order, "Checkout consolidado cancelado no Asaas",
                        g.current_user.id,
                    )
            checkout.state = "cancelled"
            db.session.commit()
            return jsonify(_checkout_public(checkout))
        except (GatewayError, ValueError, TypeError):
            db.session.rollback()
            return jsonify({"error": "cancelamento inconclusivo; concilie antes de repetir"}), 409

    @bp.get("/payments/checkouts/<int:checkout_id>")
    @require_roles(UserRole.CUSTOMER)
    def read_consolidated_checkout(checkout_id):
        checkout = AsaasCheckoutPayment.query.filter_by(
            id=checkout_id, customer_id=g.current_user.id
        ).first()
        if not checkout:
            return jsonify({"error": "checkout não encontrado"}), 404
        result = _checkout_public(checkout)
        links = AsaasCheckoutOrder.query.filter_by(checkout_id=checkout.id).all()
        result["orders"] = [
            {
                "id": link.order_id,
                "payment_status": db.session.get(Order, link.order_id).payment_status,
            }
            for link in links if db.session.get(Order, link.order_id) is not None
        ]
        return jsonify(result)

    @bp.get("/payments/checkouts/<int:checkout_id>/pix")
    @require_roles(UserRole.CUSTOMER)
    def read_consolidated_pix(checkout_id):
        checkout = AsaasCheckoutPayment.query.filter_by(
            id=checkout_id, customer_id=g.current_user.id
        ).first()
        if not checkout or checkout.billing_type != "PIX" or not checkout.external_id:
            return jsonify({"error": "Pix não disponível"}), 404
        if checkout.state not in {"pending", "paid"}:
            return jsonify({"error": "checkout ainda não está disponível para Pix"}), 409
        try:
            from .payments import _api, GatewayError
            qr = _api("GET", f"/payments/{checkout.external_id}/pixQrCode")
            return jsonify({
                "payload": qr.get("payload"),
                "encodedImage": qr.get("encodedImage"),
                "expirationDate": qr.get("expirationDate"),
            })
        except GatewayError:
            return jsonify({"error": "não foi possível consultar o Pix"}), 502
