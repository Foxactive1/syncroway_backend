"""SyncroWay / Asaas PIX hosted-invoice integration (sandbox-first).

Deliberately does NOT execute driver bank transfers: eligibility is recorded only
once the delivery is completed AND the order has been paid. This avoids
mistaking an internal ledger settlement for an actual transfer.
"""
import hmac
import json
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from flask import current_app, g, jsonify, request
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload

from .auth import require_roles
from .extensions import db
from .models import (
    AsaasCheckoutOrder, AsaasCheckoutPayment, AsaasCustomer, AsaasPayment, AsaasRecipientWallet, AsaasWebhookEvent,
    Delivery, DeliveryStatus, Order, OrderItem, OrderStatus, PaymentStatus,
    Store, Transaction, TransactionStatus, TransactionType, UserRole,
)
from .utils import money, utcnow, as_bool


class GatewayError(Exception):
    pass


def _api(method, path, payload=None):
    config = current_app.config
    if config.get("ASAAS_ENV") not in {"sandbox", "production"}:
        raise GatewayError("ASAAS_ENV inválido")
    if not config.get("ASAAS_API_KEY"):
        raise GatewayError("ASAAS_API_KEY não configurada")
    origin = ("https://api-sandbox.asaas.com" if config["ASAAS_ENV"] == "sandbox"
              else "https://api.asaas.com")
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = Request(
        origin + "/v3" + path, data=body, method=method,
        headers={
            "access_token": config["ASAAS_API_KEY"],
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "SyncroWay/1.0",
        },
    )
    try:
        with urlopen(req, timeout=15) as response:
            return json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        current_app.logger.warning(
            "Asaas HTTP %s em %s", error.code, path
        )
        raise GatewayError(f"Gateway retornou HTTP {error.code}") from error
    except (URLError, TimeoutError) as error:
        raise GatewayError(
            "Falha ou timeout na comunicação com o gateway; "
            "concilie antes de tentar novamente"
        ) from error


def _cents(value):
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _fixed_store_payout(subtotal):
    """88% exatos do subtotal da mercadoria, arredondados em centavos."""
    return _cents(_cents(subtotal) * Decimal("0.88"))


def _store_order(order):
    """Cada pedido atual pertence a exatamente uma loja.

    Usa joinedload para evitar N+1 ao acessar item.product.store_id.
    """
    if order.type != "product":
        return None
    items = (
        db.session.query(OrderItem)
        .options(joinedload(OrderItem.product))
        .filter(
            OrderItem.order_id == order.id,
            OrderItem.product_id.isnot(None),
        )
        .all()
    )
    ids = {item.product.store_id for item in items if item.product}
    if len(ids) != 1:
        return None
    return db.session.get(Store, ids.pop())


def _public(payment):
    return {
        "id": payment.id,
        "order_id": payment.order_id,
        "state": payment.state,
        "billing_type": payment.billing_type,
        "amount": money(payment.amount),
        "invoice_url": payment.invoice_url,
    }


def _customer_id(user, cpf):
    existing = AsaasCustomer.query.filter_by(user_id=user.id).first()
    if existing:
        return existing.external_id
    digits = "".join(char for char in str(cpf or "") if char.isdigit())
    if len(digits) not in (11, 14):
        raise ValueError("Informe CPF/CNPJ válido do pagador")
    # Não persistimos CPF/CNPJ localmente. Em caso de timeout, concilie
    # manualmente o customer externo antes de tentar de novo (Asaas pode
    # criar duplicatas).
    remote = _api("POST", "/customers", {
        "name": user.name,
        "email": user.email,
        "cpfCnpj": digits,
        "externalReference": f"sw-user-{user.id}",
    })
    record = AsaasCustomer(user_id=user.id, external_id=remote["id"])
    db.session.add(record)
    db.session.commit()
    return record.external_id


def register_payment_routes(bp):
    @bp.post("/admin/payments/store-wallets/<int:store_id>")
    @require_roles(UserRole.ADMIN)
    def save_store_wallet(store_id):
        store = db.session.get(Store, store_id)
        if not store:
            return jsonify({"error": "loja não encontrada"}), 404
        data = request.get_json(silent=True) or {}
        wallet = str(data.get("wallet_id") or "").strip()
        if not wallet or len(wallet) > 100:
            return jsonify({"error": "wallet_id inválido"}), 400
        row = AsaasRecipientWallet.query.filter_by(store_id=store.id).first()
        if not row:
            row = AsaasRecipientWallet(store_id=store.id, wallet_id=wallet)
            db.session.add(row)
        row.wallet_id = wallet
        # Deve ser ativada SOMENTE após operador verificar o dono da carteira.
        row.enabled = as_bool(data.get("verified"))
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            return jsonify({"error": "carteira já associada a outra loja"}), 409
        return jsonify({"store_id": store.id, "enabled": row.enabled})

    @bp.post("/payments/checkouts")
    @require_roles(UserRole.CUSTOMER)
    def create_consolidated_checkout():
        """Emite uma única cobrança PIX para vários pedidos do mesmo cliente."""
        if not current_app.config.get("ASAAS_ENABLED"):
            return jsonify({"error": "gateway não habilitado"}), 503
        incoming = request.get_json(silent=True) or {}
        raw_ids = incoming.get("order_ids")
        billing_type = str(incoming.get("billing_type") or "PIX").strip().upper()
        if billing_type not in {"PIX", "BOLETO"}:
            return jsonify({"error": "checkout consolidado aceita PIX ou BOLETO"}), 400
        selected_method = billing_type.lower()
        if not isinstance(raw_ids, list) or not raw_ids or len(raw_ids) > 30:
            return jsonify({"error": "informe de 1 a 30 order_ids"}), 400
        try:
            order_ids = sorted({int(value) for value in raw_ids})
        except (TypeError, ValueError):
            return jsonify({"error": "order_ids inválidos"}), 400
        if len(order_ids) != len(raw_ids) or any(value <= 0 for value in order_ids):
            return jsonify({"error": "order_ids duplicados ou inválidos"}), 400

        orders = (Order.query.filter(
            Order.id.in_(order_ids), Order.customer_id == g.current_user.id
        ).order_by(Order.id).with_for_update().all())
        if len(orders) != len(order_ids):
            return jsonify({"error": "um ou mais pedidos não foram encontrados"}), 404

        existing_links = AsaasCheckoutOrder.query.filter(
            AsaasCheckoutOrder.order_id.in_(order_ids)
        ).all()
        if existing_links:
            checkout_ids = {row.checkout_id for row in existing_links}
            if len(checkout_ids) == 1 and len(existing_links) == len(order_ids):
                existing = db.session.get(AsaasCheckoutPayment, next(iter(checkout_ids)))
                linked_ids = {
                    row.order_id for row in AsaasCheckoutOrder.query.filter_by(
                        checkout_id=next(iter(checkout_ids))
                    ).all()
                }
                if existing and linked_ids == set(order_ids) and existing.external_id:
                    return jsonify({
                        "id": existing.id, "state": existing.state,
                        "amount": money(existing.amount), "invoice_url": existing.invoice_url,
                        "order_ids": order_ids,
                    }), 200
            return jsonify({"error": "há pedido já vinculado a outra cobrança"}), 409

        if any(
            order.payment_status != PaymentStatus.PENDING
            or order.status == OrderStatus.CANCELLED
            or order.payment_method != selected_method
            or order.total_amount <= 0
            or (order.payment_release_at and order.payment_release_at < utcnow())
            or AsaasPayment.query.filter_by(order_id=order.id).first()
            for order in orders
        ):
            return jsonify({"error": "todos os pedidos devem estar pendentes, dentro do prazo e sem cobrança individual"}), 409

        allocations = []
        split_by_wallet = {}
        total = Decimal("0.00")
        for order in orders:
            store = _store_order(order)
            if not store:
                return jsonify({"error": f"pedido {order.id} não pertence a uma única loja"}), 409
            wallet = AsaasRecipientWallet.query.filter_by(
                store_id=store.id, enabled=True
            ).first()
            if not wallet:
                return jsonify({"error": f"loja {store.id} sem carteira Asaas verificada"}), 409
            subtotal = _cents(order.subtotal)
            delivery_fee = _cents(order.delivery_fee or 0)
            payout = _fixed_store_payout(subtotal)
            commission = _cents(subtotal - payout)
            if subtotal <= 0 or _cents(payout + commission) != subtotal:
                return jsonify({"error": "não foi possível reconciliar o rateio da loja"}), 409
            allocations.append((order, store, subtotal, payout, commission, delivery_fee))
            split_by_wallet[wallet.wallet_id] = _cents(
                split_by_wallet.get(wallet.wallet_id, Decimal("0.00")) + payout
            )
            total += _cents(order.total_amount)

        total = _cents(total)
        expected_total = _cents(sum(
            (row[2] + row[5] for row in allocations), Decimal("0.00")
        ))
        split_total = _cents(sum(split_by_wallet.values(), Decimal("0.00")))
        if total <= 0 or total != expected_total or split_total > total:
            return jsonify({"error": "valor total ou rateio do checkout não confere com mercadorias e entregas"}), 409

        digits = "".join(c for c in str(incoming.get("cpf_cnpj") or "") if c.isdigit())
        if not AsaasCustomer.query.filter_by(user_id=g.current_user.id).first() and len(digits) not in (11, 14):
            return jsonify({"error": "CPF/CNPJ do pagador é necessário na primeira cobrança"}), 400

        checkout = AsaasCheckoutPayment(
            customer_id=g.current_user.id, amount=total, billing_type=billing_type,
            state="creating",
        )
        db.session.add(checkout)
        db.session.flush()
        for order, store, subtotal, payout, commission, delivery_fee in allocations:
            # Sincroniza o ledger criado no checkout original com a regra fixa
            # deste checkout: 12% plataforma / 88% loja sobre mercadorias.
            order.commission_value = commission
            commission_rows = Transaction.query.filter_by(
                order_id=order.id, type=TransactionType.COMMISSION
            ).all()
            store_rows = Transaction.query.filter_by(
                order_id=order.id, type=TransactionType.STORE_RECEIVABLE
            ).all()
            delivery_rows = Transaction.query.filter_by(
                order_id=order.id, type=TransactionType.DELIVERY_FEE
            ).all()
            if len(commission_rows) > 1 or len(store_rows) > 1 or len(delivery_rows) > 1:
                db.session.rollback()
                return jsonify({"error": f"ledger financeiro duplicado no pedido {order.id}"}), 409
            if commission_rows:
                commission_rows[0].amount = commission
            else:
                db.session.add(Transaction(
                    order_id=order.id, type=TransactionType.COMMISSION,
                    amount=commission, beneficiary="platform",
                    status=TransactionStatus.PENDING,
                ))
            if store_rows:
                store_rows[0].amount = payout
            else:
                db.session.add(Transaction(
                    order_id=order.id, type=TransactionType.STORE_RECEIVABLE,
                    amount=payout, beneficiary="store",
                    beneficiary_id=store.owner_id, status=TransactionStatus.PENDING,
                ))
            if delivery_rows:
                delivery_rows[0].amount = delivery_fee
            else:
                db.session.add(Transaction(
                    order_id=order.id, type=TransactionType.DELIVERY_FEE,
                    amount=delivery_fee, beneficiary="driver",
                    status=TransactionStatus.PENDING,
                ))
            db.session.add(AsaasCheckoutOrder(
                checkout_id=checkout.id, order_id=order.id, store_id=store.id,
                store_subtotal=subtotal, store_payout=payout,
                platform_commission=commission, delivery_fee=delivery_fee,
            ))
        # Commit antes do gateway: timeout não pode criar cobrança duplicada.
        db.session.commit()

        try:
            customer = _customer_id(g.current_user, incoming.get("cpf_cnpj"))
            split = [
                {"walletId": wallet_id, "fixedValue": float(value)}
                for wallet_id, value in sorted(split_by_wallet.items())
            ]
            remote = _api("POST", "/payments", {
                "customer": customer,
                "billingType": billing_type,
                "value": float(total),
                "dueDate": (date.today() + timedelta(days=1)).isoformat(),
                "description": f"SyncroWay checkout {checkout.id} ({len(orders)} pedidos)"[:500],
                "externalReference": f"sw-checkout-{checkout.id}",
                "split": split,
            })
            checkout.external_id = remote["id"]
            checkout.invoice_url = (
                remote.get("bankSlipUrl") if billing_type == "BOLETO"
                else remote.get("invoiceUrl")
            ) or remote.get("invoiceUrl")
            checkout.state = "pending"
            db.session.commit()
            return jsonify({
                "id": checkout.id, "state": checkout.state,
                "amount": money(checkout.amount), "invoice_url": checkout.invoice_url,
                "billing_type": checkout.billing_type, "order_ids": order_ids,
                "allocation": {
                    "stores_total": money(split_total),
                    "platform_commission_total": money(sum(
                        (row[4] for row in allocations), Decimal("0.00")
                    )),
                    "delivery_fees_held_for_driver": money(sum(
                        (row[5] for row in allocations), Decimal("0.00")
                    )),
                },
            }), 201
        except (GatewayError, KeyError, ValueError) as error:
            checkout.state = "unknown"
            checkout.error = "gateway-error"
            db.session.commit()
            current_app.logger.warning("Checkout Asaas inconclusivo id=%s: %s", checkout.id, error)
            return jsonify({"error": "cobrança inconclusiva; concilie no suporte antes de repetir"}), 502

    @bp.get("/payments/checkouts/<int:checkout_id>")
    @require_roles(UserRole.CUSTOMER)
    def read_consolidated_checkout(checkout_id):
        checkout = AsaasCheckoutPayment.query.filter_by(
            id=checkout_id, customer_id=g.current_user.id
        ).first()
        if not checkout:
            return jsonify({"error": "checkout não encontrado"}), 404
        links = AsaasCheckoutOrder.query.filter_by(checkout_id=checkout.id).order_by(
            AsaasCheckoutOrder.order_id
        ).all()
        return jsonify({
            "id": checkout.id, "state": checkout.state,
            "amount": money(checkout.amount), "invoice_url": checkout.invoice_url,
            "billing_type": checkout.billing_type,
            "orders": [{
                "order_id": row.order_id,
                "payment_status": db.session.get(Order, row.order_id).payment_status,
            } for row in links],
        })

    @bp.get("/payments/checkouts/<int:checkout_id>/pix")
    @require_roles(UserRole.CUSTOMER)
    def get_consolidated_checkout_pix(checkout_id):
        checkout = AsaasCheckoutPayment.query.filter_by(
            id=checkout_id, customer_id=g.current_user.id
        ).first()
        if not checkout or checkout.billing_type != "PIX" or not checkout.external_id:
            return jsonify({"error": "Pix não disponível"}), 404
        try:
            qr = _api("GET", f"/payments/{checkout.external_id}/pixQrCode")
            return jsonify({
                "payload": qr.get("payload"),
                "encodedImage": qr.get("encodedImage"),
                "expirationDate": qr.get("expirationDate"),
            })
        except GatewayError:
            return jsonify({"error": "não foi possível consultar o Pix"}), 502

    @bp.get("/payments/checkouts/<int:checkout_id>/boleto")
    @require_roles(UserRole.CUSTOMER)
    def get_consolidated_checkout_boleto(checkout_id):
        checkout = AsaasCheckoutPayment.query.filter_by(
            id=checkout_id, customer_id=g.current_user.id
        ).first()
        if not checkout or checkout.billing_type != "BOLETO" or not checkout.external_id:
            return jsonify({"error": "Boleto não disponível"}), 404
        try:
            remote = _api("GET", f"/payments/{checkout.external_id}")
            fields = _api("GET", f"/payments/{checkout.external_id}/identificationField")
            return jsonify({
                "bankSlipUrl": remote.get("bankSlipUrl") or checkout.invoice_url,
                "invoiceUrl": remote.get("invoiceUrl"),
                "identificationField": fields.get("identificationField"),
                "barCode": fields.get("barCode"),
                "nossoNumero": fields.get("nossoNumero"),
                "dueDate": remote.get("dueDate"),
                "value": remote.get("value"),
            })
        except GatewayError:
            return jsonify({"error": "não foi possível consultar o boleto"}), 502

    @bp.post("/payments/orders/<int:order_id>")
    @require_roles(UserRole.CUSTOMER)
    def create_order_payment(order_id):
        if not current_app.config.get("ASAAS_ENABLED"):
            return jsonify({"error": "gateway não habilitado"}), 503
        order = (db.session.query(Order)
                 .filter_by(id=order_id, customer_id=g.current_user.id)
                 .with_for_update()
                 .first())
        if not order:
            return jsonify({"error": "pedido não encontrado"}), 404
        if order.payment_status != PaymentStatus.PENDING \
                or order.status == OrderStatus.CANCELLED:
            return jsonify({"error": "pedido não está aguardando pagamento"}), 409
        if order.payment_method not in ("pix", "boleto", "card_online"):
            return jsonify({"error": "forma de pagamento offline"}), 409
        if order.total_amount <= 0:
            return jsonify({"error": "valor do pedido inválido"}), 409
        if order.payment_release_at and order.payment_release_at < utcnow():
            return jsonify({"error": "Prazo para iniciar pagamento expirado"}), 409
        existing = AsaasPayment.query.filter_by(order_id=order.id).first()
        if existing:
            if existing.external_id:
                return jsonify(_public(existing)), 200
            return jsonify({
                "error": "cobrança com criação inconclusiva; "
                         "concilie na Asaas antes de repetir"
            }), 409
        store = _store_order(order)
        if not store:
            return jsonify({"error": "pedido sem loja única"}), 409
        wallet = AsaasRecipientWallet.query.filter_by(
            store_id=store.id, enabled=True
        ).first()
        if not wallet:
            return jsonify({
                "error": "loja ainda não possui carteira Asaas verificada"
            }), 409
        # Valida antes de criar o marcador durável "creating".
        incoming = request.get_json(silent=True) or {}
        digits = "".join(c for c in str(incoming.get("cpf_cnpj") or "")
                         if c.isdigit())
        if not AsaasCustomer.query.filter_by(user_id=g.current_user.id).first() \
                and len(digits) not in (11, 14):
            return jsonify({
                "error": "CPF/CNPJ do pagador é necessário na primeira cobrança"
            }), 400
        # Percentual sobre *netValue*: reparte taxas proporcionalmente. A parte
        # do entregador fica na conta emissora e só é paga APÓS a entrega.
        merchant_gross = _cents(order.subtotal - order.commission_value)
        share = (merchant_gross / order.total_amount * 100).quantize(
            Decimal("0.0001")
        )
        if share < 0 or share > 100:
            return jsonify({"error": "configuração de split inválida"}), 409
        pay = AsaasPayment(
            order_id=order.id,
            amount=order.total_amount,
            billing_type={
                "pix": "PIX", "boleto": "BOLETO",
                "card_online": "CREDIT_CARD",
            }[order.payment_method],
            split_wallet_id=wallet.wallet_id,
            split_percent=share,
        )
        db.session.add(pay)
        # Marcador durável ANTES da chamada remota evita cobrança dupla em retry.
        db.session.commit()
        try:
            customer = _customer_id(g.current_user, incoming.get("cpf_cnpj"))
            remote = _api("POST", "/payments", {
                "customer": customer,
                "billingType": pay.billing_type,
                "value": float(pay.amount),
                "dueDate": (date.today() + timedelta(days=1)).isoformat(),
                "description": f"SyncroWay pedido {order.code}"[:500],
                "externalReference": f"sw-order-{order.id}",
                "split": [{
                    "walletId": pay.split_wallet_id,
                    "percentualValue": float(pay.split_percent),
                }],
            })
            pay.external_id = remote["id"]
            pay.invoice_url = (
                remote.get("bankSlipUrl") if pay.billing_type == "BOLETO"
                else remote.get("invoiceUrl")
            ) or remote.get("invoiceUrl")
            db.session.refresh(order)
            pay.state = "paid" if order.payment_status == PaymentStatus.PAID else "pending"
            db.session.commit()
            current_app.logger.info(
                "Asaas cobrança criada order=%s pay=%s external=%s",
                order.id, pay.id, pay.external_id,
            )
            return jsonify(_public(pay)), 201
        except ValueError as error:
            pay.state = "unknown"
            pay.error = "customer-data"
            db.session.commit()
            return jsonify({"error": str(error)}), 400
        except (GatewayError, KeyError) as error:
            pay.state = "unknown"
            pay.error = "gateway-error"
            db.session.commit()
            current_app.logger.warning(
                "Cobrança inconclusiva para pedido %s: %s", order.id, error
            )
            return jsonify({
                "error": "cobrança inconclusiva; "
                         "contate o suporte para conciliação"
            }), 502

    @bp.get("/payments/orders/<int:order_id>")
    @require_roles(UserRole.CUSTOMER)
    def read_order_payment(order_id):
        order = Order.query.filter_by(
            id=order_id, customer_id=g.current_user.id
        ).first()
        if not order:
            return jsonify({"error": "pedido não encontrado"}), 404
        pay = AsaasPayment.query.filter_by(order_id=order_id).first()
        if not pay:
            return jsonify({"error": "cobrança não encontrada"}), 404
        return jsonify({
            **_public(pay),
            "order_payment_status": order.payment_status,
        })

    @bp.get("/payments/orders/<int:order_id>/pix")
    @require_roles(UserRole.CUSTOMER)
    def get_order_pix(order_id):
        order = Order.query.filter_by(
            id=order_id, customer_id=g.current_user.id
        ).first()
        pay = AsaasPayment.query.filter_by(order_id=order_id).first() if order else None
        if not pay or pay.billing_type != "PIX" or not pay.external_id:
            return jsonify({"error": "Pix não disponível"}), 404
        try:
            qr = _api("GET", f"/payments/{pay.external_id}/pixQrCode")
            return jsonify({
                "payload": qr.get("payload"),
                "encodedImage": qr.get("encodedImage"),
                "expirationDate": qr.get("expirationDate"),
            })
        except GatewayError:
            return jsonify({"error": "não foi possível consultar o Pix"}), 502

    @bp.get("/payments/orders/<int:order_id>/boleto")
    @require_roles(UserRole.CUSTOMER)
    def get_order_boleto(order_id):
        order = Order.query.filter_by(
            id=order_id, customer_id=g.current_user.id
        ).first()
        pay = AsaasPayment.query.filter_by(order_id=order_id).first() if order else None
        if not pay or pay.billing_type != "BOLETO" or not pay.external_id:
            return jsonify({"error": "Boleto não disponível"}), 404
        try:
            remote = _api("GET", f"/payments/{pay.external_id}")
            fields = _api("GET", f"/payments/{pay.external_id}/identificationField")
            return jsonify({
                "bankSlipUrl": remote.get("bankSlipUrl") or pay.invoice_url,
                "invoiceUrl": remote.get("invoiceUrl"),
                "identificationField": fields.get("identificationField"),
                "barCode": fields.get("barCode"),
                "nossoNumero": fields.get("nossoNumero"),
                "dueDate": remote.get("dueDate"),
                "value": remote.get("value"),
            })
        except GatewayError:
            return jsonify({"error": "não foi possível consultar o boleto"}), 502

    @bp.post("/webhooks/asaas")
    def asaas_webhook():
        token = current_app.config.get("ASAAS_WEBHOOK_TOKEN", "")
        provided = request.headers.get("asaas-access-token", "")
        if not token or not hmac.compare_digest(token, provided):
            return jsonify({"error": "não autorizado"}), 401
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"error": "JSON inválido"}), 400
        eid = str(payload.get("id") or "")
        event = str(payload.get("event") or "")
        remote = payload.get("payment") or {}
        pid = remote.get("id") if isinstance(remote, dict) else None
        if not eid or len(eid) > 160 or not event:
            return jsonify({"error": "evento inválido"}), 400
        # Insert atômico + efeitos de negócio. UNIQUE rejeita duplicatas.
        if db.session.get(AsaasWebhookEvent, eid):
            return jsonify({"ok": True, "duplicate": True})
        db.session.add(AsaasWebhookEvent(
            id=eid, event_type=event, payment_id=pid, payload=payload,
        ))
        pay = AsaasPayment.query.filter_by(external_id=pid).first() if pid else None
        checkout_pay = AsaasCheckoutPayment.query.filter_by(external_id=pid).first() if pid else None
        external_ref = str(remote.get("externalReference", "")) if isinstance(remote, dict) else ""
        if not pay and not checkout_pay and (external_ref.startswith("sw-order-") or external_ref.startswith("sw-checkout-")):
            # Gateway callback may race the local external_id commit. Retry it;
            # never acknowledge and permanently discard a business event.
            db.session.rollback()
            return jsonify({"error": "cobrança ainda não conciliada; repetir evento"}), 503
        if checkout_pay:
            links = AsaasCheckoutOrder.query.filter_by(
                checkout_id=checkout_pay.id
            ).order_by(AsaasCheckoutOrder.order_id).all()
            checkout_orders = Order.query.filter(
                Order.id.in_([link.order_id for link in links])
            ).order_by(Order.id).with_for_update().all()
            if event in {"PAYMENT_RECEIVED", "PAYMENT_CONFIRMED"}:
                if any(order.payment_status == PaymentStatus.REFUNDED for order in checkout_orders):
                    checkout_pay.state = "paid_after_refund_review"
                elif any(order.status == OrderStatus.CANCELLED for order in checkout_orders):
                    checkout_pay.state = "paid_after_cancel_review"
                    current_app.logger.error("Pagamento tardio em checkout cancelado %s", checkout_pay.id)
                else:
                    for order in checkout_orders:
                        order.payment_status = PaymentStatus.PAID
                    checkout_pay.state = "paid"
            elif event == "PAYMENT_REFUNDED":
                for order in checkout_orders:
                    order.payment_status = PaymentStatus.REFUNDED
                checkout_pay.state = "refunded"
            elif event == "PAYMENT_PARTIALLY_REFUNDED":
                checkout_pay.state = "partial_refund_review"
            elif event in {"PAYMENT_DELETED", "PAYMENT_OVERDUE"}:
                if all(order.payment_status == PaymentStatus.PENDING for order in checkout_orders):
                    checkout_pay.state = "overdue" if event == "PAYMENT_OVERDUE" else "cancelled"
                    if event == "PAYMENT_DELETED":
                        from .operations import cancel_unpaid_order
                        can_cancel = all(
                            order.status != OrderStatus.CANCELLED
                            and (not order.delivery or order.delivery.status in {
                                DeliveryStatus.AWAITING_DRIVER, DeliveryStatus.ASSIGNED,
                            })
                            for order in checkout_orders
                        )
                        if not can_cancel:
                            checkout_pay.state = "cancel_review"
                        else:
                            for order in checkout_orders:
                                cancel_unpaid_order(order, "Cobrança consolidada removida no gateway")
        elif pay:
            order = Order.query.filter_by(id=pay.order_id).with_for_update().first()
            if event in {"PAYMENT_RECEIVED", "PAYMENT_CONFIRMED"}:
                # Não restaura estado refunded em callbacks fora de ordem.
                if order.payment_status not in {PaymentStatus.REFUNDED,
                                                PaymentStatus.PAID}:
                    order.payment_status = PaymentStatus.PAID
                if order.payment_status == PaymentStatus.PAID:
                    pay.state = "paid"
                    if order.status == OrderStatus.CANCELLED:
                        pay.state = "paid_after_cancel_review"
                        # Never revive a cancelled order whose stock was released.
                        current_app.logger.error("Pagamento tardio em pedido cancelado %s", order.id)
            elif event in {"PAYMENT_REFUNDED", "PAYMENT_PARTIALLY_REFUNDED"}:
                # Refunds parciais exigem reconciliação financeira manual.
                if event == "PAYMENT_REFUNDED":
                    order.payment_status = PaymentStatus.REFUNDED
                    pay.state = "refunded"
                else:
                    pay.state = "partial_refund_review"
            elif event in {"PAYMENT_DELETED", "PAYMENT_OVERDUE"}:
                if order.payment_status == PaymentStatus.PENDING:
                    pay.state = ("overdue" if event == "PAYMENT_OVERDUE" else "cancelled")
                    if event == "PAYMENT_DELETED":
                        from .operations import cancel_unpaid_order
                        try:
                            cancel_unpaid_order(order, "Cobrança removida no gateway")
                        except ValueError:
                            pay.state = "cancel_review"
            elif event == "PAYMENT_SPLIT_DONE":
                # Não assume que toda wallet foi paga; concilie splitId/valores.
                pass
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            return jsonify({"ok": True, "duplicate": True})
        return jsonify({"ok": True})

    @bp.post("/admin/payments/checkouts/<int:checkout_id>/reconcile")
    @require_roles(UserRole.ADMIN)
    def reconcile_consolidated_checkout(checkout_id):
        checkout = db.session.get(AsaasCheckoutPayment, checkout_id)
        if not checkout:
            return jsonify({"error": "checkout não encontrado"}), 404
        payload = request.get_json(silent=True) or {}
        external_id = str(payload.get("external_id") or checkout.external_id or "")
        if not external_id.startswith("pay_") or not external_id.replace("_", "").isalnum():
            return jsonify({"error": "external_id inválido"}), 400
        try:
            remote = _api("GET", "/payments/" + external_id)
            if (remote.get("externalReference") != f"sw-checkout-{checkout.id}"
                    or _cents(remote.get("value", 0)) != _cents(checkout.amount)):
                return jsonify({"error": "referência ou valor da cobrança incompatível"}), 409
            orders = (Order.query.join(
                AsaasCheckoutOrder, AsaasCheckoutOrder.order_id == Order.id
            ).filter(AsaasCheckoutOrder.checkout_id == checkout.id)
             .order_by(Order.id).with_for_update().all())
            checkout.external_id = external_id
            status = remote.get("status")
            if status in {"RECEIVED", "CONFIRMED"}:
                if any(o.status == OrderStatus.CANCELLED or o.payment_status == PaymentStatus.REFUNDED for o in orders):
                    checkout.state = "paid_after_cancel_review"
                else:
                    for order in orders:
                        order.payment_status = PaymentStatus.PAID
                    checkout.state = "paid"
            elif status == "REFUNDED":
                for order in orders:
                    order.payment_status = PaymentStatus.REFUNDED
                checkout.state = "refunded"
            elif remote.get("deleted"):
                checkout.state = "cancelled"
                from .operations import cancel_unpaid_order
                can_cancel = all(
                    order.payment_status == PaymentStatus.PENDING
                    and order.status != OrderStatus.CANCELLED
                    and (not order.delivery or order.delivery.status in {
                        DeliveryStatus.AWAITING_DRIVER, DeliveryStatus.ASSIGNED,
                    })
                    for order in orders
                )
                if not can_cancel:
                    checkout.state = "cancel_review"
                else:
                    for order in orders:
                        cancel_unpaid_order(order, "Checkout consolidado removido; conciliação administrativa", g.current_user.id)
            elif status == "OVERDUE":
                checkout.state = "overdue"
            elif status == "PENDING":
                checkout.state = "pending"
            else:
                checkout.state = "gateway_review"
            db.session.commit()
            return jsonify({
                "id": checkout.id, "state": checkout.state,
                "order_ids": [order.id for order in orders],
            })
        except (GatewayError, ValueError, TypeError):
            db.session.rollback()
            return jsonify({"error": "Não foi possível conciliar; confira o gateway"}), 502

    @bp.post("/admin/payments/checkouts/<int:checkout_id>/cancel")
    @require_roles(UserRole.ADMIN)
    def cancel_consolidated_checkout(checkout_id):
        checkout = db.session.get(AsaasCheckoutPayment, checkout_id)
        if not checkout or not checkout.external_id:
            return jsonify({"error": "checkout sem cobrança conciliada"}), 409
        orders = (Order.query.join(
            AsaasCheckoutOrder, AsaasCheckoutOrder.order_id == Order.id
        ).filter(AsaasCheckoutOrder.checkout_id == checkout.id)
         .order_by(Order.id).with_for_update().all())
        if not orders or any(
            order.payment_status != PaymentStatus.PENDING
            or order.status == OrderStatus.CANCELLED
            or (order.delivery and order.delivery.status not in {
                DeliveryStatus.AWAITING_DRIVER, DeliveryStatus.ASSIGNED,
            })
            for order in orders
        ):
            return jsonify({"error": "todos os pedidos devem estar pendentes e sem entrega iniciada"}), 409
        try:
            remote = _api("GET", "/payments/" + checkout.external_id)
            if remote.get("externalReference") != f"sw-checkout-{checkout.id}" or remote.get("status") not in {"PENDING", "OVERDUE"}:
                return jsonify({"error": "concilie o status atual antes de cancelar"}), 409
            if not remote.get("deleted"):
                deleted = _api("DELETE", "/payments/" + checkout.external_id)
                if not deleted.get("deleted"):
                    raise GatewayError("remoção não confirmada")
            from .operations import cancel_unpaid_order
            for order in orders:
                cancel_unpaid_order(order, "Checkout consolidado cancelado no gateway", g.current_user.id)
            checkout.state = "cancelled"
            db.session.commit()
            return jsonify({"id": checkout.id, "state": checkout.state})
        except (GatewayError, ValueError):
            db.session.rollback()
            return jsonify({"error": "cancelamento inconclusivo; concilie antes de repetir"}), 409

    @bp.get("/driver/receivables")
    @require_roles(UserRole.DRIVER)
    def driver_receivables():
        txs = (
            db.session.query(Transaction)
            .join(Order, Transaction.order_id == Order.id)
            .join(Delivery, Delivery.order_id == Order.id)
            .filter(
                Transaction.type == TransactionType.DELIVERY_FEE,
                Transaction.beneficiary_id == g.current_user.id,
            )
            .all()
        )
        eligible = [
            tx for tx in txs
            if tx.order.payment_status == PaymentStatus.PAID
            and tx.order.delivery.status == DeliveryStatus.DELIVERED
        ]
        total = sum((t.amount for t in eligible), Decimal("0"))
        pending = sum((t.amount for t in eligible
                       if t.status == TransactionStatus.PENDING), Decimal("0"))
        settled = sum((t.amount for t in eligible
                       if t.status == TransactionStatus.SETTLED), Decimal("0"))
        return jsonify({
            "eligible_total": money(total),
            "eligible_pending": money(pending),
            "transferred_total": money(settled),
            "note": ("Liquidado internamente não comprova transferência; "
                     "confirme comprovante externo."),
        })