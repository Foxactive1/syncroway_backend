"""SyncroWay / Asaas PIX hosted-invoice integration (sandbox-first).

Deliberately does NOT execute driver bank transfers: eligibility is recorded only
once the delivery is completed AND the order has been paid. This avoids
mistaking an internal ledger settlement for an actual transfer.
"""
import hmac
import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from flask import current_app, g, jsonify, request
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload

from .auth import require_roles
from .extensions import db
from .models import (
    AsaasCheckoutOrder, AsaasCheckoutPayment, AsaasCustomer, AsaasPayment,
    AsaasRecipientWallet, AsaasWebhookEvent, AuditLog,
    Delivery, DeliveryStatus, Order, OrderItem, OrderStatus, PaymentStatus,
    Store, Transaction, TransactionStatus, TransactionType, UserRole,
)
from .utils import money, utcnow as _utcnow


class GatewayError(Exception):
    """Falha na chamada ao Asaas.

    status: código HTTP quando o gateway respondeu (None = timeout/rede,
            resultado ambíguo). detail: corpo da resposta (truncado).
    """

    def __init__(self, message, status=None, detail=""):
        super().__init__(message)
        self.status = status
        self.detail = detail


# Evita consultas repetidas ao gateway por cobrança (rota /refresh).
_REFRESH_MIN_SECONDS = 10
_last_refresh = {}

# Valor mínimo de uma cobrança de cartão de crédito no Asaas. Como o cartão
# online gera uma cobrança por pedido/loja (diferente do Pix consolidado),
# a regra vale por pedido, não pelo total do carrinho multiloja.
CARD_MINIMUM_AMOUNT = Decimal("20.00")


def _brl(value):
    """Formata Decimal como moeda pt-BR para mensagens ao cliente."""
    text = f"{_cents(value):,.2f}".replace(",", "X").replace(".", ",")
    return "R$ " + text.replace("X", ".")


def card_minimum_error(order, store=None):
    """Erro estruturado de um pedido abaixo do mínimo (ou None)."""
    return card_minimum_errors([(order, store)])


def card_minimum_errors(order_stores):
    """Erro estruturado e amigável dos pedidos abaixo do mínimo do cartão.

    Recebe pares (pedido, loja). Retorna None quando todos atingem o
    mínimo. Nunca inclui detalhe técnico do gateway; isso fica só no
    log do servidor.
    """
    below = []
    for order, store in order_stores:
        amount = _cents(order.total_amount)
        if amount >= CARD_MINIMUM_AMOUNT:
            continue
        below.append({
            "order_id": order.id,
            "code": order.code,
            "store_id": getattr(store, "id", None),
            "store_name": getattr(store, "name", None),
            "amount": str(amount),
            "missing_amount": str(CARD_MINIMUM_AMOUNT - amount),
        })
    if not below:
        return None
    details = "; ".join(
        f"o pedido {item['code']}"
        + (f" da loja {item['store_name']}" if item["store_name"] else "")
        + f" está em {_brl(Decimal(item['amount']))} "
          f"(faltam {_brl(Decimal(item['missing_amount']))})"
        for item in below
    )
    message = (
        f"O cartão online exige valor mínimo de {_brl(CARD_MINIMUM_AMOUNT)} "
        f"por pedido, pois é gerada uma cobrança por loja: {details}. "
        "Adicione itens dessa loja ou pague com Pix."
    )
    return {
        "error": message,
        "code": "card_minimum_not_met",
        "minimum_amount": str(CARD_MINIMUM_AMOUNT),
        "orders": below,
    }


_ASAAS_HOSTS = {"api.asaas.com", "api-sandbox.asaas.com"}


def _validate_gateway_url(url):
    """Falha fechado: só https para os hosts oficiais do Asaas.

    A origem já é fixa no código (sandbox/produção); validar esquema e
    host antes de abrir é defesa em profundidade para que nenhuma
    mudança futura transforme isso em SSRF ou vaze a chave (Bandit B310).
    """
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.hostname not in _ASAAS_HOSTS:
        raise GatewayError("URL do gateway não permitida")
    return url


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
        _validate_gateway_url(origin + "/v3" + path), data=body, method=method,
        headers={
            "access_token": config["ASAAS_API_KEY"],
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "SyncroWay/1.0",
        },
    )
    try:
        # URL validada em _validate_gateway_url: https + host Asaas fixo.
        with urlopen(req, timeout=15) as response:  # nosec B310
            raw = response.read().decode("utf-8")
            if not raw.strip():
                return {}
            try:
                return json.loads(raw)
            except json.JSONDecodeError as error:
                raise GatewayError("Resposta JSON inválida do gateway") from error
    except HTTPError as error:
        try:
            snippet = error.read().decode("utf-8", errors="replace")[:500]
        except Exception:
            snippet = ""
        current_app.logger.warning(
            "Asaas HTTP %s em %s — body: %s", error.code, path, snippet
        )
        raise GatewayError(
            f"Gateway retornou HTTP {error.code}",
            status=error.code, detail=snippet,
        ) from error
    except (URLError, TimeoutError) as error:
        raise GatewayError(
            "Falha ou timeout na comunicação com o gateway; "
            "concilie antes de tentar novamente"
        ) from error


def _cents(value):
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _fixed_store_payout(subtotal):
    """Retorna 88% do subtotal bruto da mercadoria, arredondado em centavos."""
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
        "refunded_amount": money(payment.refunded_amount or 0),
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
    from .consolidated_payments import register_consolidated_payment_routes
    from .payment_method import register_payment_method_routes
    from .refunds import register_refund_routes
    register_consolidated_payment_routes(bp)
    register_payment_method_routes(bp)
    register_refund_routes(bp)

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
        row.enabled = bool(data.get("verified", False))
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            return jsonify({"error": "carteira já associada a outra loja"}), 409
        return jsonify({"store_id": store.id, "enabled": row.enabled})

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
        if order.payment_method not in ("pix", "card_online"):
            return jsonify({"error": "forma de pagamento offline"}), 409
        if order.total_amount <= Decimal("0.00"):
            return jsonify({"error": "valor do pedido inválido"}), 409
        # Dupla cobrança entre fluxos (lote 1): o consolidado já recusava
        # pedido com cobrança individual; o inverso faltava.
        link = AsaasCheckoutOrder.query.filter_by(order_id=order.id).first()
        if link:
            checkout = db.session.get(AsaasCheckoutPayment, link.checkout_id)
            if checkout and checkout.state not in {"cancelled", "refunded"}:
                return jsonify({
                    "error": "pedido já possui cobrança consolidada; "
                             "pague pelo checkout consolidado"
                }), 409
        existing = AsaasPayment.query.filter_by(order_id=order.id).first()
        if existing:
            # Só devolve cobrança utilizável; estado morto não entrega
            # invoice_url inválida ao frontend (correção 4).
            if existing.external_id and existing.state in {
                    "pending", "paid", "partially_refunded"}:
                return jsonify(_public(existing)), 200
            if existing.state in {"overdue", "cancelled", "refused",
                                  "paid_after_cancel_review"}:
                # Reemissão (lote 2): cobrança vencida ainda é pagável no
                # Asaas — invalida a antiga antes de criar outra, senão
                # seriam duas cobranças pagáveis para o mesmo pedido.
                if existing.state == "overdue" and existing.external_id:
                    try:
                        remote = _api("GET",
                                      f"/payments/{existing.external_id}")
                        if str(remote.get("status") or "").upper() in {
                                "RECEIVED", "CONFIRMED",
                                "RECEIVED_IN_CASH"}:
                            return jsonify({
                                "error": "cobrança anterior consta paga; "
                                         "atualize o pedido"}), 409
                        if not remote.get("deleted"):
                            deleted = _api(
                                "DELETE", f"/payments/{existing.external_id}")
                            if not deleted.get("deleted"):
                                raise GatewayError("remoção não confirmada")
                    except GatewayError:
                        db.session.rollback()
                        return jsonify({
                            "error": "não foi possível invalidar a "
                                     "cobrança vencida; tente novamente"
                        }), 502
                if existing.state == "paid_after_cancel_review":
                    # Cobrança antiga paga após troca/cancelamento: a
                    # linha sai para a nova cobrança, mas a trilha do
                    # dinheiro em revisão fica na auditoria.
                    db.session.add(AuditLog(
                        actor_id=g.current_user.id,
                        action="payment.review_charge_superseded",
                        entity="order", entity_id=order.id,
                        diff={"charge_id": existing.id,
                              "external_id": existing.external_id,
                              "amount": str(existing.amount)},
                        ip=request.remote_addr))
                db.session.delete(existing)
                db.session.flush()
            else:
                return jsonify({
                    "error": "cobrança com criação inconclusiva; "
                             "concilie na Asaas antes de repetir"
                }), 409
        store = _store_order(order)
        if not store:
            return jsonify({"error": "pedido sem loja única"}), 409
        # Corpo lido cedo: no cartão, o frontend informa todos os pedidos
        # do carrinho (order_ids) para validar o lote inteiro antes da
        # primeira cobrança e nunca gerar cobranças parciais.
        incoming = request.get_json(silent=True) or {}
        if order.payment_method == "card_online":
            # Valida o mínimo por pedido ANTES de qualquer chamada ao
            # gateway ou marcador de cobrança: nada é criado no Asaas.
            pairs = [(order, store)]
            raw_ids = incoming.get("order_ids")
            if isinstance(raw_ids, list):
                sibling_ids = {
                    int(value) for value in raw_ids
                    if isinstance(value, int) and value != order.id
                }
                for sibling_id in sorted(sibling_ids)[:19]:
                    sibling = (db.session.query(Order)
                               .filter_by(id=sibling_id,
                                          customer_id=g.current_user.id)
                               .first())
                    if sibling and sibling.payment_method == "card_online" \
                            and sibling.payment_status == PaymentStatus.PENDING:
                        pairs.append((sibling, _store_order(sibling)))
            minimum_error = card_minimum_errors(pairs)
            if minimum_error:
                return jsonify(minimum_error), 422
        split_on = bool(current_app.config.get("ASAAS_SPLIT_ENABLED"))
        wallet = None
        if split_on:
            wallet = AsaasRecipientWallet.query.filter_by(
                store_id=store.id, enabled=True
            ).first()
            if not wallet:
                return jsonify({
                    "error": "loja ainda não possui carteira Asaas verificada"
                }), 409
        # Valida antes de criar o marcador durável "creating".
        digits = "".join(c for c in str(incoming.get("cpf_cnpj") or "")
                         if c.isdigit())
        if not AsaasCustomer.query.filter_by(user_id=g.current_user.id).first() \
                and len(digits) not in (11, 14):
            return jsonify({
                "error": "CPF/CNPJ do pagador é necessário na primeira cobrança"
            }), 400
        share = None
        if split_on:
            # Percentual sobre *netValue*: reparte taxas proporcionalmente. A
            # parte do entregador fica na conta emissora e só é paga APÓS a
            # entrega.
            merchant_gross = _cents(order.subtotal - order.commission_value)
            if merchant_gross < Decimal("0.00"):
                return jsonify({"error": "configuração de split inválida"}), 409
            share = ((merchant_gross / order.total_amount) * Decimal("100")).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            if share < Decimal("0.00") or share > Decimal("100.00"):
                return jsonify({"error": "configuração de split inválida"}), 409
        pay = AsaasPayment(
            order_id=order.id,
            amount=order.total_amount,
            billing_type="PIX" if order.payment_method == "pix" else "CREDIT_CARD",
            split_wallet_id=wallet.wallet_id if wallet else None,
            split_percent=share,
            state="creating",
        )
        db.session.add(pay)
        # Marcador durável ANTES da chamada remota evita cobrança dupla em retry.
        db.session.commit()
        try:
            customer = _customer_id(g.current_user, incoming.get("cpf_cnpj"))
            body = {
                "customer": customer,
                "billingType": pay.billing_type,
                "value": float(pay.amount),
                "dueDate": (date.today() + timedelta(days=1)).isoformat(),
                "description": f"SyncroWay pedido {order.code}"[:500],
                "externalReference": f"sw-order-{order.id}",
            }
            if split_on:
                body["split"] = [{
                    "walletId": pay.split_wallet_id,
                    "fixedValue": float(_fixed_store_payout(order.subtotal)),
                }]
            remote = _api("POST", "/payments", body)
            pay.external_id = remote["id"]
            pay.invoice_url = remote.get("invoiceUrl")
            pay.state = "pending"
            db.session.commit()
            current_app.logger.info(
                "Asaas cobrança criada order=%s pay=%s external=%s",
                order.id, pay.id, pay.external_id,
            )
            return jsonify(_public(pay)), 201
        except ValueError as error:
            # Dado do pagador rejeitado antes de qualquer chamada remota:
            # nada foi cobrado, libera nova tentativa.
            db.session.delete(pay)
            db.session.commit()
            return jsonify({"error": str(error)}), 400
        except (GatewayError, KeyError) as error:
            status = getattr(error, "status", None)
            detail = getattr(error, "detail", "") or ""
            # Detalhe técnico (HTTP, JSON do Asaas, ambiente) fica só no
            # log do servidor; ao cliente vai apenas mensagem amigável.
            current_app.logger.warning(
                "Cobrança falhou pedido %s: %s %s", order.id, error, detail
            )
            if status is not None and 400 <= status < 500:
                # Recusa definitiva do gateway (chave, CPF, split, valor):
                # nenhuma cobrança foi criada. Remove o marcador "creating"
                # para permitir nova tentativa após corrigir a causa.
                db.session.delete(pay)
                db.session.commit()
                if "invalid_value" in detail and (
                        "mínimo" in detail or "minimo" in detail.lower()):
                    # Defesa em profundidade: a validação local já barra
                    # antes, mas se o gateway recusar por valor mínimo,
                    # responde a mesma mensagem amigável estruturada.
                    minimum_error = card_minimum_error(order, store)
                    if minimum_error:
                        return jsonify(minimum_error), 422
                    return jsonify({
                        "error": (
                            "O cartão online exige valor mínimo de "
                            f"{_brl(CARD_MINIMUM_AMOUNT)} por pedido. "
                            "Adicione itens da loja ou pague com Pix."
                        ),
                        "code": "card_minimum_not_met",
                        "minimum_amount": str(CARD_MINIMUM_AMOUNT),
                    }), 422
                return jsonify({
                    "error": "Não foi possível gerar a cobrança; confira os "
                             "dados e tente novamente ou pague com Pix."
                }), 422
            # Timeout/rede/5xx/resposta inesperada: resultado ambíguo.
            # Mantém o marcador para evitar cobrança duplicada.
            pay.state = "unknown"
            pay.error = "gateway-error"
            db.session.commit()
            return jsonify({
                "error": "A cobrança ficou inconclusiva; contate o suporte "
                         "para conciliação antes de tentar novamente."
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

    @bp.post("/payments/orders/<int:order_id>/refresh")
    @require_roles(UserRole.CUSTOMER)
    def refresh_order_payment(order_id):
        """Consulta o Asaas e sincroniza o estado local (complementa o webhook)."""
        order = (db.session.query(Order)
                 .filter_by(id=order_id, customer_id=g.current_user.id)
                 .with_for_update().first())
        pay = AsaasPayment.query.filter_by(order_id=order_id).first() if order else None
        if not pay or not pay.external_id:
            return jsonify({"error": "cobrança não encontrada"}), 404

        now = datetime.now(timezone.utc).timestamp()
        if now - _last_refresh.get(pay.id, 0) < _REFRESH_MIN_SECONDS:
            return jsonify({"error": "aguarde alguns segundos para atualizar"}), 429
        _last_refresh[pay.id] = now

        try:
            remote = _api("GET", f"/payments/{pay.external_id}")
        except GatewayError:
            return jsonify({"error": "não foi possível consultar o gateway"}), 502

        status = str(remote.get("status") or "").upper()
        # Cobrança morta (invalidada numa troca de método/cancelamento):
        # refresh tardio nunca marca o pedido pago nem estornado — o
        # dinheiro dela é revisão do admin, igual ao webhook.
        dead_charge = pay.state in {"cancelled", "refused",
                                    "paid_after_cancel_review"}
        if status in {"RECEIVED", "CONFIRMED", "RECEIVED_IN_CASH"}:
            # Conferência de valor antes da baixa (correção 1).
            remote_value = _cents(remote.get("value") or "0")
            if remote_value != _cents(pay.amount):
                pay.state = "gateway_review"
                db.session.commit()
                current_app.logger.error(
                    "Asaas refresh valor divergente order=%s esperado=%s "
                    "recebido=%s", order.id, pay.amount, remote_value)
                return jsonify({**_public(pay),
                                "order_payment_status": order.payment_status})
            if dead_charge:
                pay.state = "paid_after_cancel_review"
            elif order.payment_status == PaymentStatus.REFUNDED:
                pay.state = "refunded"
            elif order.status == OrderStatus.CANCELLED:
                pay.state = "paid_after_cancel_review"
            else:
                order.payment_status = PaymentStatus.PAID
                pay.state = "paid"
        elif status == "OVERDUE" and pay.state == "pending":
            pay.state = "overdue"
        elif status in {"REFUNDED"}:
            if not dead_charge:
                order.payment_status = PaymentStatus.REFUNDED
            pay.state = "refunded"
        # PENDING / demais estados: nada a alterar localmente.
        db.session.commit()
        return jsonify({**_public(pay), "order_payment_status": order.payment_status})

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
        event_record = AsaasWebhookEvent(
            id=eid, event_type=event, payment_id=pid, payload=payload,
        )
        db.session.add(event_record)
        try:
            db.session.flush()
        except IntegrityError:
            db.session.rollback()
            return jsonify({"ok": True, "duplicate": True})
        from .models import AsaasCheckoutPayment, AsaasCheckoutOrder
        pay = AsaasPayment.query.filter_by(external_id=pid).first() if pid else None
        checkout = (
            AsaasCheckoutPayment.query.filter_by(external_id=pid).first()
            if pid else None
        )
        if not pay and not checkout:
            # Cobrança desconhecida: só pedir retry (503) para eventos com
            # efeito financeiro/estado que precisam conciliar quando a
            # cobrança aparecer (corrida criação x webhook). Eventos
            # informativos de cobrança desconhecida — ex.: PAYMENT_CREATED
            # antigo reenviado pelo Asaas, de outra base — são ignorados com
            # 200: responder 503 neles gera penalização da fila de webhooks
            # sem nenhum ganho, porque nunca haverá o que conciliar.
            retry_events = {
                "PAYMENT_RECEIVED", "PAYMENT_CONFIRMED", "PAYMENT_REFUNDED",
                "PAYMENT_PARTIALLY_REFUNDED", "PAYMENT_DELETED",
                "PAYMENT_CHARGEBACK_REQUESTED",
            }
            # Conta Asaas compartilhada com outro projeto (ex.: innova-
            # ecommerce, externalReference PED...): cada configuração de
            # webhook recebe eventos de TODAS as cobranças da conta. Só
            # pedir retry para referência do próprio SyncroWay
            # (sw-order-*/sw-checkout-*); referência estrangeira nunca
            # vai conciliar aqui e o 503 penaliza a fila (22-23/12/2026).
            own_reference = isinstance(remote, dict) and str(
                remote.get("externalReference") or ""
            ).startswith(("sw-order-", "sw-checkout-"))
            if event in retry_events and own_reference:
                # Evento financeiro antigo de cobrança que nunca existiu
                # nesta base (ex.: PAYMENT_RECEIVED de 02/11 reenviado em
                # dezembro): retry nunca vai conciliar e só penaliza a
                # fila. Só pedir retry para evento recente, em que a
                # corrida criação x webhook ainda é plausível.
                created_raw = str(payload.get("dateCreated") or "")
                try:
                    created = datetime.strptime(
                        created_raw, "%Y-%m-%d %H:%M:%S"
                    ).replace(tzinfo=timezone.utc)
                except ValueError:
                    created = None
                if created is None or datetime.now(timezone.utc) - created <= timedelta(days=7):
                    db.session.rollback()
                    return jsonify({"error": "cobrança não encontrada para conciliação"}), 503
            event_record.processed_status = "ignored"
            db.session.commit()
            return jsonify({"ok": True, "ignored": True})

        from .operations import cancel_unpaid_order, return_stock_and_coupon

        # Lock das linhas (cobrança + pedidos em ordem de id) serializa
        # webhooks concorrentes: devolução de estoque 1x e sem regressão.
        if pay:
            pay = (db.session.query(AsaasPayment)
                   .filter_by(id=pay.id).with_for_update().first())
            order_ids = [pay.order_id]
        else:
            checkout = (db.session.query(AsaasCheckoutPayment)
                        .filter_by(id=checkout.id).with_for_update().first())
            order_ids = [link.order_id for link in
                         AsaasCheckoutOrder.query
                         .filter_by(checkout_id=checkout.id).all()]
        orders = (db.session.query(Order)
                  .filter(Order.id.in_(order_ids))
                  .order_by(Order.id).with_for_update().all())
        charge = pay or checkout

        def _remote_value():
            try:
                return _cents(remote.get("value"))
            except Exception:
                return None

        if event in {"PAYMENT_RECEIVED", "PAYMENT_CONFIRMED"}:
            # Conferência de valor e referência antes da baixa (correção 1).
            expected_amount = charge.amount
            expected_ref = (f"sw-order-{pay.order_id}" if pay
                            else f"sw-checkout-{checkout.id}")
            remote_value = _remote_value()
            if remote_value is None:
                # Valor não-numérico: ignora com 200, sem penalizar a fila.
                event_record.processed_status = "ignored"
                db.session.commit()
                current_app.logger.warning(
                    "Asaas webhook valor não-numérico event=%s", eid)
                return jsonify({"ok": True, "ignored": True})
            if (remote_value != _cents(expected_amount)
                    or remote.get("externalReference") not in (None, expected_ref)):
                event_record.processed_status = "amount_mismatch_review"
                if charge.state not in {"paid", "refunded",
                                        "partial_refund_review"}:
                    charge.state = "gateway_review"
                db.session.commit()
                current_app.logger.error(
                    "Asaas webhook valor/referência divergente event=%s "
                    "esperado=%s recebido=%s", eid, expected_amount, remote_value)
                return jsonify({"ok": True, "review": True})
            if charge.state in {"cancelled", "refused",
                                "paid_after_cancel_review"}:
                # Cobrança antiga paga depois de invalidada (troca de
                # método/cancelamento): NÃO marca pedido pago — o
                # pedido segue no método novo e o dinheiro desta
                # cobrança cai em revisão para estorno manual.
                charge.state = "paid_after_cancel_review"
                event_record.processed_status = "review"
                db.session.commit()
                current_app.logger.warning(
                    "Asaas webhook cobrança morta paga event=%s "
                    "charge=%s: revisão, pedido não marcado pago",
                    eid, charge.external_id)
                return jsonify({"ok": True, "review": True})
            cancelled_order_found = False
            refunded_order_found = False
            for order in orders:
                if order.payment_status in {PaymentStatus.REFUNDED,
                                            PaymentStatus.CHARGEBACK}:
                    refunded_order_found = True
                elif order.status == OrderStatus.CANCELLED:
                    cancelled_order_found = True
                else:
                    order.payment_status = PaymentStatus.PAID
            if charge.state == "partial_refund_review":
                pass  # RECEIVED atrasado não apaga a revisão de estorno parcial
            elif refunded_order_found:
                charge.state = "refunded"
            elif cancelled_order_found:
                charge.state = "paid_after_cancel_review"
            else:
                charge.state = "paid"

        elif event in {"PAYMENT_REFUNDED", "PAYMENT_PARTIALLY_REFUNDED",
                       "PAYMENT_CHARGEBACK_REQUESTED",
                       "PAYMENT_CHARGEBACK_DISPUTE",
                       "PAYMENT_AWAITING_CHARGEBACK_REVERSAL",
                       "PAYMENT_CREDIT_CARD_CAPTURE_REFUSED"}:
            from .refunds import apply_refund_ledger, cents as _rcents
            if charge.state in {"cancelled", "refused",
                                "paid_after_cancel_review"} \
                    and event != "PAYMENT_CREDIT_CARD_CAPTURE_REFUSED":
                # Estorno/chargeback da cobrança antiga (invalidada
                # numa troca de método): o dinheiro dela voltou, mas o
                # pedido segue vivo no método novo — nada de cancelar
                # pedido/devolver estoque por esta cobrança.
                if event == "PAYMENT_REFUNDED":
                    charge.state = "refunded"
                    charge.refunded_amount = _rcents(charge.amount)
                elif event == "PAYMENT_CHARGEBACK_REQUESTED":
                    charge.state = "chargeback"
                elif charge.state != "paid_after_cancel_review":
                    charge.state = ("partial_refund_review"
                                    if event == "PAYMENT_PARTIALLY_REFUNDED"
                                    else "chargeback_review")
                event_record.processed_status = "review"
            elif event == "PAYMENT_CREDIT_CARD_CAPTURE_REFUSED":
                # Recusa de cartão: cobrança morta, reemitível (lote 2);
                # pedido continua pendente aguardando nova tentativa.
                if charge.state in {"creating", "pending"}:
                    charge.state = "refused"
            elif event in {"PAYMENT_CHARGEBACK_DISPUTE",
                           "PAYMENT_AWAITING_CHARGEBACK_REVERSAL"}:
                if charge.state != "chargeback":
                    charge.state = "chargeback_review"
                for order in orders:
                    if order.payment_status == PaymentStatus.PAID:
                        order.payment_status = PaymentStatus.CHARGEBACK
            else:
                kind = ("chargeback"
                        if event == "PAYMENT_CHARGEBACK_REQUESTED"
                        else "refund")
                # Valor acumulado estornado segundo o gateway, quando
                # informado; sem ele, REFUNDED/CHARGEBACK = saldo total
                # restante e PARTIALLY sem valor = revisão (não inventa).
                reported = None
                for key in ("refundedValue", "refundValue",
                            "chargebackValue"):
                    if isinstance(remote, dict) and remote.get(key) is not None:
                        try:
                            reported = _rcents(remote[key])
                        except Exception:
                            reported = None
                        break
                already = _rcents(charge.refunded_amount or 0)
                if event == "PAYMENT_PARTIALLY_REFUNDED" and reported is None:
                    if already > 0 and charge.state == "partially_refunded":
                        pass  # eco do estorno já registrado pelo endpoint
                    elif charge.state != "refunded":
                        charge.state = "partial_refund_review"
                else:
                    target = reported if reported is not None \
                        else _rcents(charge.amount)
                    target = min(target, _rcents(charge.amount))
                    delta = target - already
                    if delta > 0:
                        # Rateia o delta entre os pedidos do checkout
                        # proporcional ao saldo estornável de cada um.
                        refundable = [
                            max(_rcents(o.total_amount)
                                - _rcents(o.refunded_amount or 0),
                                Decimal("0.00")) for o in orders]
                        from .refunds import _allocate
                        shares = _allocate(delta, refundable)
                        for order, share in zip(orders, shares):
                            if share <= 0:
                                continue
                            if order.payment_status == PaymentStatus.PENDING \
                                    and kind == "refund":
                                # Estorno antes do pagamento: cancela e
                                # libera estoque/cupom (lote 1), sem
                                # ledger de reversão de venda inexistente.
                                order.payment_status = PaymentStatus.REFUNDED
                                order.refunded_amount = _rcents(
                                    order.refunded_amount or 0) + share
                                if order.status != OrderStatus.CANCELLED:
                                    order.status = OrderStatus.CANCELLED
                                    order.cancelled_at = \
                                        order.cancelled_at or _utcnow()
                                    order.cancellation_reason = (
                                        "Cobrança estornada no Asaas "
                                        "antes do pagamento")
                                    if order.delivery and \
                                            order.delivery.status not in {
                                                DeliveryStatus.DELIVERED,
                                                DeliveryStatus.CANCELLED}:
                                        order.delivery.status = \
                                            DeliveryStatus.CANCELLED
                                        order.delivery.cancelled_at = _utcnow()
                                    return_stock_and_coupon(
                                        order,
                                        "Estorno antes do pagamento")
                                for tx in order.transactions:
                                    if tx.status == TransactionStatus.PENDING:
                                        tx.status = TransactionStatus.FAILED
                            else:
                                apply_refund_ledger(
                                    order, share, kind=kind,
                                    reference_key=f"{kind}:webhook:{eid}:{order.id}",
                                    reason=f"Webhook Asaas {event}")
                        charge.refunded_amount = target
                    if kind == "chargeback":
                        charge.state = "chargeback"
                        for order in orders:
                            if order.payment_status == PaymentStatus.PAID:
                                order.payment_status = \
                                    PaymentStatus.CHARGEBACK
                    elif charge.refunded_amount >= _rcents(charge.amount):
                        charge.state = "refunded"
                    elif charge.refunded_amount > 0:
                        charge.state = "partially_refunded"

        elif event == "PAYMENT_OVERDUE":
            # Atrasado após pago/estornado não regride o estado.
            if charge.state in {"creating", "pending"}:
                charge.state = "overdue"

        elif event == "PAYMENT_DELETED":
            if charge.state in {"cancelled", "paid_after_cancel_review",
                                "refunded", "paid", "partially_refunded",
                                "chargeback"}:
                # Eco da invalidação que nós mesmos fizemos (troca de
                # método/cancelamento) ou cobrança já resolvida: nunca
                # cancela o pedido, que segue vivo no método novo.
                event_record.processed_status = "ignored"
                db.session.commit()
                return jsonify({"ok": True, "ignored": True})
            blocked = False
            for order in orders:
                if order.payment_status == PaymentStatus.PENDING:
                    try:
                        cancel_unpaid_order(
                            order,
                            "Cobrança removida no Asaas; estoque liberado "
                            "após confirmação")
                    except ValueError as error:
                        # Entrega iniciada/pago: 200 com revisão, nunca 500
                        # penalizando a fila.
                        blocked = True
                        current_app.logger.warning(
                            "PAYMENT_DELETED sem cancelar pedido %s: %s",
                            order.id, error)
            if blocked:
                charge.state = "cancel_review"
                event_record.processed_status = "ignored"
            elif charge.state not in {"paid", "refunded"}:
                charge.state = "cancelled"

        elif event in {
            "PAYMENT_SPLIT_DIVERGENCE_BLOCK",
            "PAYMENT_SPLIT_DIVERGENCE_BLOCK_FINISHED",
        }:
            if charge.state not in {"paid", "refunded"}:
                charge.state = "unknown" if pay else "gateway_review"

        elif event == "PAYMENT_SPLIT_DONE":
            pass
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            return jsonify({"ok": True, "duplicate": True})
        return jsonify({"ok": True})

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
