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
    AsaasCustomer, AsaasPayment, AsaasRecipientWallet, AsaasWebhookEvent,
    AuditLog, Delivery, DeliveryStatus, Order, OrderItem, OrderStatus,
    PaymentStatus, Store, Transaction, TransactionStatus, TransactionType,
    UserRole,
)
from .utils import money, utcnow


class GatewayError(Exception):
    def __init__(self, message, definitive=False):
        super().__init__(message)
        self.definitive = definitive

def _api(method, path, payload=None):
    config = current_app.config
    if config.get("ASAAS_ENV") not in {"sandbox", "production"}:
        raise GatewayError("ASAAS_ENV inválido", definitive=True)
    if not config.get("ASAAS_API_KEY"):
        raise GatewayError("ASAAS_API_KEY não configurada", definitive=True)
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
        try:
            snippet = error.read().decode("utf-8", errors="replace")[:500]
        except Exception:
            snippet = ""
        current_app.logger.warning(
            "Asaas HTTP %s em %s — body: %s", error.code, path, snippet
        )
        raise GatewayError(
            f"Gateway retornou HTTP {error.code}",
            definitive=400 <= error.code < 500 and error.code not in (408, 409, 429),
        ) from error
    except (URLError, OSError) as error:
        raise GatewayError(
            "Falha ou timeout na comunicação com o gateway; "
            "concilie antes de tentar novamente"
        ) from error
    except ValueError as error:
        raise GatewayError("Resposta inválida do gateway") from error


def _cents(value):
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _store_order(order):
    """Cada pedido atual pertence a exatamente uma loja."""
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


# ─────────────────────────────────────────────────────────────
# FIX (BUG 7): acessor canônico para a linha AsaasPayment ativa.
# Webhook pode criar uma segunda linha em race com o checkout;
# `.first()` sem order_by retornava uma linha arbitrária.
# ─────────────────────────────────────────────────────────────
def _active_payment(order_id):
    return (
        AsaasPayment.query
        .filter_by(order_id=order_id)
        .order_by(AsaasPayment.id.desc())
        .first()
    )


# ─────────────────────────────────────────────────────────────
# FIX (BUG 2): validar CPF/CNPJ ANTES de mexer no session.
# Ordem nova: consulta remoto → se ok, retorna; se inválido,
# valida CPF e só então delete+flush. Nada pendente em erro.
# ─────────────────────────────────────────────────────────────
def _customer_id(user, cpf):
    existing = AsaasCustomer.query.filter_by(user_id=user.id).first()
    if existing:
        try:
            remote = _api("GET", f"/customers/{existing.external_id}")
            # 200 não basta: customer deletado retorna 200 com deleted=true.
            if not remote.get("deleted"):
                return existing.external_id
            current_app.logger.warning(
                "AsaasCustomer deleted para user=%s external=%s — recriando",
                user.id, existing.external_id,
            )
        except GatewayError as exc:
            current_app.logger.warning(
                "AsaasCustomer inacessível para user=%s external=%s (%s) — recriando",
                user.id, existing.external_id, exc,
            )

    # Daqui pra baixo vamos (re)criar: o CPF é obrigatório e precisa
    # ser validado antes de qualquer DELETE pendente na sessão.
    digits = "".join(char for char in str(cpf or "") if char.isdigit())
    if len(digits) not in (11, 14):
        raise ValueError("Informe CPF/CNPJ válido do pagador")

    if existing:
        db.session.delete(existing)
        db.session.flush()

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

# ═══════════════════════════════════════════════════════════════
# FONTE ÚNICA DE VERDADE — Asaas status → estado local
# ═══════════════════════════════════════════════════════════════

_RECEIVED_STATES = {"RECEIVED", "CONFIRMED", "RECEIVED_IN_CASH"}
_REFUND_STATES = {"REFUNDED", "CHARGEBACK_DISPUTE"}
_CANCELLED_STATES = {"DELETED", "DECLINED"}


def _apply_asaas_state_to_order(*, order, pay, remote_status, source, payload=None):
    """Aplica transição Asaas → estado local. Idempotente."""
    remote = str(remote_status or "").strip().upper()
    before_payment_status = order.payment_status
    before_pay_state = pay.state

    if remote in _RECEIVED_STATES:
        if order.payment_status not in {PaymentStatus.REFUNDED, PaymentStatus.PAID}:
            order.payment_status = PaymentStatus.PAID
            if hasattr(order, "paid_at") and order.paid_at is None:
                order.paid_at = utcnow()
        if order.payment_status == PaymentStatus.PAID:
            pay.state = "paid"

    elif remote in _REFUND_STATES:
        order.payment_status = PaymentStatus.REFUNDED
        pay.state = "refunded"

    elif remote == "PARTIALLY_REFUNDED":
        pay.state = "partial_refund_review"

    elif remote == "CHARGEBACK_REQUESTED":
        pay.state = "chargeback_review"

    elif remote == "AWAITING_RISK_ANALYSIS":
        pay.state = "under_review"

    elif remote == "OVERDUE":
        if order.payment_status == PaymentStatus.PENDING:
            pay.state = "expired"

    elif remote in _CANCELLED_STATES:
        if order.payment_status == PaymentStatus.PENDING:
            pay.state = "cancelled"

    elif remote == "PENDING":
        if pay.state not in {"pending", "under_review", "expired", "cancelled"}:
            pay.state = "pending"

    elif remote == "SPLIT_DONE":
        pass

    else:
        pay.state = f"unknown:{remote.lower()}"

    changed = (
        order.payment_status != before_payment_status
        or pay.state != before_pay_state
    )
    if not changed:
        return False

    db.session.add(AuditLog(
        actor_id=None,
        action="payment.reconcile",
        entity="order",
        entity_id=order.id,
        diff={
            "payment_status": {
                "from": before_payment_status, "to": order.payment_status,
            },
            "pay_state": {
                "from": before_pay_state, "to": pay.state,
            },
            "asaas": remote,
            "source": source,
        },
    ))
    current_app.logger.info(
        "Asaas state applied: order=%s source=%s remote=%s "
        "payment_status=%s→%s pay_state=%s→%s",
        order.id, source, remote,
        before_payment_status, order.payment_status,
        before_pay_state, pay.state,
    )
    return True


# ─────────────────────────────────────────────────────────────
# FIX (BUG 3): holder_info pode ser None (assinatura por token).
# ─────────────────────────────────────────────────────────────
def _create_subscription(user, plan_id, value, cycle, next_due_date,
                         credit_card=None, credit_card_holder_info=None,
                         remote_ip=None):
    """Cria assinatura recorrente no Asaas. Retorna o objeto criado."""
    cpf = (credit_card_holder_info or {}).get("cpfCnpj")
    customer_id = _customer_id(user, cpf)
    payload = {
        "customer": customer_id,
        "billingType": "CREDIT_CARD",
        "value": float(value),
        "cycle": cycle,               # "MONTHLY", "YEARLY", etc.
        "nextDueDate": next_due_date, # "YYYY-MM-DD"
        "description": f"Assinatura plano {plan_id}",
    }
    if credit_card:
        payload["creditCard"] = credit_card
        payload["creditCardHolderInfo"] = credit_card_holder_info
        payload["remoteIp"] = remote_ip
    # Se houver token, use creditCardToken em vez dos dados acima
    return _api("POST", "/subscriptions", payload)


# ═══════════════════════════════════════════════════════════════
# ROTAS
# ═══════════════════════════════════════════════════════════════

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
        row.enabled = bool(data.get("verified", False))
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            return jsonify({"error": "carteira já associada a outra loja"}), 409
        return jsonify({"store_id": store.id, "enabled": row.enabled})

    @bp.post("/merchant/orders/<int:order_id>/confirm-cash")
    @require_roles(UserRole.MERCHANT, UserRole.ADMIN)
    def confirm_cash(order_id):
        """Lojista confirma recebimento em dinheiro ou cartão na entrega.

        Rota complementar ao fluxo offline: pedidos com payment_method
        'cash' / 'card_on_delivery' ficam PENDING até a loja confirmar.
        """
        order = db.session.get(Order, order_id)
        if not order:
            return jsonify({"error": "pedido não encontrado"}), 404

        if g.current_user.role != UserRole.ADMIN:
            store = _store_order(order)
            if not store or store.owner_id != g.current_user.id:
                return jsonify({"error": "acesso negado"}), 403

        if order.payment_method not in ("cash", "card_on_delivery"):
            return jsonify({"error": "pedido não é pagamento offline"}), 409
        if order.payment_status == PaymentStatus.PAID:
            return jsonify({"error": "pagamento já confirmado"}), 409
        if order.status == OrderStatus.CANCELLED:
            return jsonify({"error": "pedido cancelado"}), 409

        order.payment_status = PaymentStatus.PAID
        if hasattr(order, "paid_at"):
            order.paid_at = utcnow()

        Transaction.query.filter_by(
            order_id=order.id, status=TransactionStatus.PENDING,
        ).update(
            {"status": TransactionStatus.SETTLED, "settled_at": utcnow()},
            synchronize_session=False,
        )

        db.session.add(AuditLog(
            actor_id=g.current_user.id,
            action="order.confirm_cash",
            entity="order", entity_id=order.id,
            diff={"payment_status": "paid", "method": order.payment_method},
            ip=request.remote_addr,
        ))
        db.session.commit()

        return jsonify({
            "order_id": order.id,
            "payment_status": order.payment_status,
            "method": order.payment_method,
        })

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
        if order.total_amount <= 0:
            return jsonify({"error": "valor do pedido inválido"}), 409

        existing = _active_payment(order.id)          # FIX (BUG 7)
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

        split_enabled = current_app.config.get("ASAAS_SPLIT_ENABLED", False)
        wallet = None
        split_payload = None
        share = Decimal("0")
        if split_enabled:
            wallet = AsaasRecipientWallet.query.filter_by(
                store_id=store.id, enabled=True
            ).first()
            if not wallet:
                return jsonify({
                    "error": "loja ainda não possui carteira Asaas verificada"
                }), 409
            # FIX (BUG 6): commission_value/subtotal podem ser NULL
            commission = order.commission_value or Decimal("0")
            subtotal = order.subtotal or Decimal("0")
            merchant_gross = _cents(subtotal - commission)
            share = (merchant_gross / order.total_amount * 100).quantize(
                Decimal("0.0001")
            )
            if share < 0 or share > 100:
                return jsonify({"error": "configuração de split inválida"}), 409
            split_payload = [{
                "walletId": wallet.wallet_id,
                "percentualValue": float(share),
            }]

        incoming = request.get_json(silent=True) or {}
        digits = "".join(c for c in str(incoming.get("cpf_cnpj") or "")
                         if c.isdigit())
        if not AsaasCustomer.query.filter_by(user_id=g.current_user.id).first() \
                and len(digits) not in (11, 14):
            return jsonify({
                "error": "CPF/CNPJ do pagador é necessário na primeira cobrança"
            }), 400

        pay = AsaasPayment(
            order_id=order.id,
            amount=order.total_amount,
            billing_type="PIX" if order.payment_method == "pix" else "CREDIT_CARD",
            split_wallet_id=(wallet.wallet_id if wallet else "no-split"),
            split_percent=share,
        )
        db.session.add(pay)
        db.session.commit()

        try:
            customer = _customer_id(g.current_user, incoming.get("cpf_cnpj"))

            remote_payload = {
                "customer": customer,
                "billingType": pay.billing_type,
                "value": float(pay.amount),
                "dueDate": (date.today() + timedelta(days=1)).isoformat(),
                "description": f"SyncroWay pedido {order.code}"[:500],
                "externalReference": f"sw-order-{order.id}",
            }
            if split_payload:
                remote_payload["split"] = split_payload

            remote = _api("POST", "/payments", remote_payload)
            pay.external_id = remote["id"]
            pay.invoice_url = remote.get("invoiceUrl")
            pay.state = "pending"
            db.session.commit()
            current_app.logger.info(
                "Asaas cobrança criada order=%s pay=%s external=%s split=%s",
                order.id, pay.id, pay.external_id, bool(split_payload),
            )
            return jsonify(_public(pay)), 201
        except ValueError as error:
            db.session.rollback()
            db.session.delete(pay)
            db.session.commit()
            return jsonify({"error": str(error)}), 400
        except (GatewayError, KeyError) as error:
            db.session.rollback()
            if getattr(error, "definitive", False):
                current_app.logger.error(
                    "Gateway recusou cobrança do pedido %s: %s", order.id, error
                )
                db.session.delete(pay)
                db.session.commit()
                return jsonify({
                    "error": "O gateway recusou a cobrança. Verifique o "
                             "CPF/CNPJ e a configuração de pagamento."
                }), 422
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

    @bp.post("/admin/payments/orders/<int:order_id>/sync")
    @require_roles(UserRole.ADMIN)
    def sync_payment_status(order_id):
        """Consulta o Asaas e sincroniza o status local (admin/manual)."""
        if not current_app.config.get("ASAAS_ENABLED"):
            return jsonify({"error": "gateway não habilitado"}), 503

        pay = _active_payment(order_id)               # FIX (BUG 7)
        if not pay or not pay.external_id:
            return jsonify({"error": "cobrança não encontrada"}), 404

        order = (db.session.query(Order)
                 .filter_by(id=order_id).with_for_update().first())
        if not order:
            return jsonify({"error": "pedido não encontrado"}), 404

        try:
            remote = _api("GET", f"/payments/{pay.external_id}")
        except GatewayError as exc:
            return jsonify({"error": f"falha ao consultar Asaas: {exc}"}), 502

        remote_status = str(remote.get("status") or "")
        changed = _apply_asaas_state_to_order(
            order=order, pay=pay,
            remote_status=remote_status,
            source="sync_admin", payload=remote,
        )

        if changed:
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
                current_app.logger.exception(
                    "Falha ao persistir sincronização Asaas do pedido %s",
                    order_id,
                )
                return jsonify({
                    "error": "não foi possível salvar a sincronização"
                }), 500

        return jsonify({
            "order_id": order_id,
            "asaas_status": remote_status.lower(),
            "payment_status": order.payment_status,
            "pay_state": pay.state,
            "changed": changed,
        })

    @bp.post("/payments/orders/<int:order_id>/refresh")
    @require_roles(UserRole.CUSTOMER)
    def refresh_order_payment(order_id):
        """Cliente força sync quando a UI ficou presa em 'aguardando'."""
        if not current_app.config.get("ASAAS_ENABLED"):
            return jsonify({"error": "gateway não habilitado"}), 503

        order = (Order.query
                 .filter_by(id=order_id, customer_id=g.current_user.id)
                 .with_for_update().first())
        if not order:
            return jsonify({"error": "pedido não encontrado"}), 404

        pay = _active_payment(order_id)               # FIX (BUG 7)
        if not pay or not pay.external_id:
            return jsonify({"error": "cobrança não encontrada"}), 404

        cutoff = utcnow() - timedelta(seconds=10)
        recent = (
            db.session.query(AuditLog.id)
            .filter(
                AuditLog.entity == "order",
                AuditLog.entity_id == order_id,
                AuditLog.action == "payment.reconcile",
                AuditLog.created_at > cutoff,
            )
            .first()
        )
        if recent:
            return jsonify({
                "error": "aguarde alguns segundos antes de tentar de novo"
            }), 429

        try:
            remote = _api("GET", f"/payments/{pay.external_id}")
        except GatewayError as exc:
            return jsonify({"error": f"falha ao consultar Asaas: {exc}"}), 502

        remote_status = str(remote.get("status") or "")
        changed = _apply_asaas_state_to_order(
            order=order, pay=pay,
            remote_status=remote_status,
            source="refresh_customer", payload=remote,
        )

        if changed:
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
                current_app.logger.exception(
                    "Falha ao persistir refresh Asaas do pedido %s",
                    order_id,
                )
                return jsonify({
                    "error": "não foi possível salvar o refresh"
                }), 500

        return jsonify({
            "order_id": order_id,
            "asaas_status": remote_status.lower(),
            "payment_status": order.payment_status,
            "pay_state": pay.state,
            "changed": changed,
        })

    @bp.get("/payments/orders/<int:order_id>")
    @require_roles(UserRole.CUSTOMER)
    def read_order_payment(order_id):
        order = Order.query.filter_by(
            id=order_id, customer_id=g.current_user.id
        ).first()
        if not order:
            return jsonify({"error": "pedido não encontrado"}), 404
        pay = _active_payment(order_id)               # FIX (BUG 7)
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
        pay = _active_payment(order_id) if order else None   # FIX (BUG 7)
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

    # ─────────────────────────────────────────────────────────
    # FIX (BUGs 1, 4, 5): rota MOVIDA para dentro da função
    # (indent 4, decorator agora referencia `bp` válido); value
    # com `or 0` (null-safe); rollback no except.
    # ─────────────────────────────────────────────────────────
    @bp.post("/payments/subscriptions")
    @require_roles(UserRole.CUSTOMER)
    def create_subscription():
        if not current_app.config.get("ASAAS_ENABLED"):
            return jsonify({"error": "gateway não habilitado"}), 503

        data = request.get_json(silent=True) or {}
        plan_id = data.get("plan_id")
        cycle = str(data.get("cycle", "MONTHLY")).upper()
        value = _cents(data.get("value") or 0)                # FIX (BUG 4)
        next_due_date = data.get("next_due_date")             # "YYYY-MM-DD"

        if not plan_id or value <= 0 or not next_due_date:
            return jsonify({
                "error": "plan_id, value e next_due_date são obrigatórios"
            }), 400

        try:
            sub = _create_subscription(
                user=g.current_user,
                plan_id=plan_id,
                value=value,
                cycle=cycle,
                next_due_date=next_due_date,
                credit_card=data.get("credit_card"),
                credit_card_holder_info=data.get("credit_card_holder_info"),
                remote_ip=request.remote_addr,
            )
        except ValueError as exc:
            db.session.rollback()                             # FIX (BUG 5)
            return jsonify({"error": str(exc)}), 400
        except GatewayError as exc:
            db.session.rollback()                             # FIX (BUG 5)
            return jsonify({"error": str(exc)}), 502

        # TODO persistir AsaasSubscription; se essa escrita falhar,
        # cancele a assinatura remota via _api("DELETE", f"/subscriptions/{sub['id']}")
        # para não deixar cobrança recorrente órfã.
        return jsonify({
            "subscription_id": sub["id"],
            "status": sub.get("status"),
            "next_due_date": sub.get("nextDueDate"),
        }), 201

    @bp.post("/webhooks/asaas")
    def asaas_webhook():
        """Recebe eventos Asaas com semântica at-least-once.

        Ordem crítica (Asaas pausa a fila após 15 falhas consecutivas):
          1. Auth — único caminho que retorna 401.
          2. Validação de formato — 400 só se payload é inválido.
          3. Persistir evento (COMMIT) antes de qualquer regra de negócio.
          4. Processar estado local em try/except — falhas NÃO propagam.
          5. SEMPRE 200 (exceto 401/400 acima).
        """
        # ─── 1. AUTH ───────────────────────────────────────────
        token = current_app.config.get("ASAAS_WEBHOOK_TOKEN", "")
        provided = request.headers.get("asaas-access-token", "")
        if not token or not hmac.compare_digest(
            token.encode("utf-8"), provided.encode("utf-8")
        ):
            return jsonify({"error": "não autorizado"}), 401

        # ─── 2. VALIDAÇÃO DE FORMATO ──────────────────────────
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"error": "JSON inválido"}), 400
        eid = str(payload.get("id") or "")
        event = str(payload.get("event") or "")
        remote = payload.get("payment") or {}
        pid = remote.get("id") if isinstance(remote, dict) else None
        if not eid or len(eid) > 160 or not event:
            return jsonify({"error": "evento inválido"}), 400

        # ─── 3. IDEMPOTÊNCIA + PERSISTIR PRIMEIRO ─────────────
        if db.session.get(AsaasWebhookEvent, eid):
            return jsonify({"ok": True, "duplicate": True})

        try:
            db.session.add(AsaasWebhookEvent(
                id=eid, event_type=event, payment_id=pid, payload=payload,
            ))
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            return jsonify({"ok": True, "duplicate": True})

        # ─── 4. PROCESSAR (NUNCA PROPAGA EXCEÇÃO) ─────────────
        try:
            pay = (
                AsaasPayment.query.filter_by(external_id=pid).first()
                if pid else None
            )

            if not pay and pid and isinstance(remote, dict):
                ext_ref = str(remote.get("externalReference") or "")
                if ext_ref.startswith("sw-order-"):
                    try:
                        order_id = int(ext_ref.removeprefix("sw-order-"))
                    except (ValueError, AttributeError):
                        order_id = None
                    if order_id:
                        order = db.session.get(Order, order_id)
                        if order:
                            remote_billing = str(
                                remote.get("billingType") or "PIX"
                            ).upper()
                            if remote_billing not in ("PIX", "CREDIT_CARD"):
                                remote_billing = "PIX"

                            # FIX (BUG 7): pegar a linha mais recente,
                            # não uma linha arbitrária
                            pay = _active_payment(order.id)
                            if pay and not pay.external_id:
                                pay.external_id = pid
                                pay.state = "pending"
                                if pay.billing_type not in ("PIX", "CREDIT_CARD"):
                                    pay.billing_type = remote_billing
                            elif not pay:
                                pay = AsaasPayment(
                                    order_id=order.id,
                                    external_id=pid,
                                    amount=order.total_amount,
                                    billing_type=remote_billing,
                                    state="pending",
                                    split_wallet_id="no-split",
                                    split_percent=Decimal("0"),
                                )
                                db.session.add(pay)
                                db.session.flush()
                            current_app.logger.warning(
                                "webhook: AsaasPayment completado para "
                                "order=%s (race webhook×checkout) billing=%s",
                                order.id, remote_billing,
                            )

            if pay:
                order = db.session.get(Order, pay.order_id)
                if order:
                    event_status = event.removeprefix("PAYMENT_")
                    remote_status = (
                        remote.get("status") if isinstance(remote, dict)
                        else None
                    ) or event_status
                    if event == "PAYMENT_PARTIALLY_REFUNDED":
                        remote_status = "PARTIALLY_REFUNDED"
                    elif event == "PAYMENT_SPLIT_DONE":
                        remote_status = "SPLIT_DONE"
                    _apply_asaas_state_to_order(
                        order=order, pay=pay,
                        remote_status=remote_status,
                        source="webhook", payload=payload,
                    )
            db.session.commit()

        except Exception:
            db.session.rollback()
            current_app.logger.exception(
                "webhook processing failed event_id=%s event=%s pid=%s "
                "— evento persistido, reconciliação vai reprocessar",
                eid, event, pid,
            )

        # ─── 5. SEMPRE 200 ────────────────────────────────────
        return jsonify({"ok": True}), 200

    @bp.get("/driver/receivables")
    @require_roles(UserRole.DRIVER)
    def driver_receivables():
        rows = (
            db.session.query(Transaction)
            .join(Order, Transaction.order_id == Order.id)
            .join(Delivery, Delivery.order_id == Order.id)
            .filter(
                Transaction.type == TransactionType.DELIVERY_FEE,
                Transaction.beneficiary_id == g.current_user.id,
                Order.payment_status == PaymentStatus.PAID,
                Delivery.status == DeliveryStatus.DELIVERED,
            )
            .distinct()
            .all()
        )
        eligible = rows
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
