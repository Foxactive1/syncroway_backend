"""Troca de método de pagamento pelo cliente (pix/card_online/cash).

Contrato: POST /api/orders/<id>/payment-method troca o grupo inteiro
do checkout atomicamente, invalida a cobrança viva (verificando no
gateway), e os fluxos existentes geram a cobrança do novo método sem
duplicar. Cobrança antiga paga depois cai em revisão no webhook.
"""
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest

import test_sprint2 as fixture_module
from app.extensions import db
from app.models import (AsaasCheckoutOrder, AsaasCheckoutPayment,
                        AsaasCustomer, AsaasPayment, AuditLog, Order,
                        Product, Store, User)
from app.payments import GatewayError
from app.utils import utcnow


@pytest.fixture
def case():
    c = fixture_module.Sprint2TestCase(methodName='runTest')
    c.setUp()
    c.app.config['DELIVERY_FEE_FROM_CLIENT'] = False
    c.app.config['DELIVERY_FEE_PER_STORE'] = '7'
    c.app.config['ASAAS_ENABLED'] = True
    c.app.config['ASAAS_ENV'] = 'sandbox'
    with c.app.app_context():
        db.session.add(AsaasCustomer(
            user_id=c.customer_id, external_id='cus_test'))
        db.session.commit()
    yield c
    c.tearDown()


class FakeGateway:
    """Asaas mockado: registra chamadas e mantém estado remoto."""

    def __init__(self):
        self.calls = []
        self.remote = {}
        self.counter = 0

    def __call__(self, method, path, payload=None):
        self.calls.append((method, path, payload))
        if method == 'POST' and path == '/payments':
            self.counter += 1
            external_id = f'pay_new_{self.counter}'
            self.remote[external_id] = {
                'status': 'PENDING', 'value': payload['value'],
                'deleted': False}
            return {'id': external_id,
                    'invoiceUrl': f'https://sandbox.asaas.com/i/{external_id}'}
        external_id = path.rsplit('/', 1)[-1]
        if method == 'GET':
            return dict(self.remote.get(
                external_id, {'status': 'PENDING', 'deleted': False}))
        if method == 'DELETE':
            self.remote.setdefault(external_id, {})['deleted'] = True
            return {'deleted': True}
        raise AssertionError(f'chamada inesperada {method} {path}')

    def posts(self):
        return [payload for method, path, payload in self.calls
                if method == 'POST' and path == '/payments']

    def deletes(self):
        return [path for method, path, _ in self.calls if method == 'DELETE']


def checkout(c, headers, method, product_ids=None):
    for product_id in (product_ids or [c.product_id]):
        result = c.client.post('/api/cart/items', headers=headers,
                               json={'product_id': product_id, 'quantity': 1})
        assert result.status_code == 201, result.get_json()
    result = c.client.post('/api/checkout', headers=headers, json={
        'address': 'Rua teste', 'payment_method': method})
    assert result.status_code == 201, result.get_json()
    return [order['id'] for order in result.get_json()['orders']]


def swap(c, headers, order_id, method):
    return c.client.post(f'/api/orders/{order_id}/payment-method',
                         headers=headers, json={'payment_method': method})


def webhook(c, event, eid, external_id, value):
    return c.client.post(
        '/api/webhooks/asaas',
        headers={'asaas-access-token': 'test-webhook-token'},
        json={'id': eid, 'event': event,
              'payment': {'id': external_id, 'value': value}})


def add_second_store(c):
    with c.app.app_context():
        store = Store(owner_id=c.merchant_id, category_id=c.category_id,
                      name='Loja Dois', address='Rua Dois, 2',
                      commission_rate=Decimal('0.12'))
        db.session.add(store)
        db.session.flush()
        product = Product(store_id=store.id, category_id=c.category_id,
                          name='Produto Dois', sku='TST-2',
                          price=Decimal('50'), stock=5)
        db.session.add(product)
        db.session.commit()
        return product.id


def order_state(c, order_id):
    with c.app.app_context():
        order = db.session.get(Order, order_id)
        return order.payment_method, order.status, order.payment_status


# ─── Fluxos ponta a ponta (gateway mockado) ─────────────────────────

def test_cash_para_pix_gera_consolidado(case):
    headers = case.auth('cliente@test.local')
    (oid,) = checkout(case, headers, 'cash')
    fake = FakeGateway()
    with patch('app.payments._api', side_effect=fake):
        response = swap(case, headers, oid, 'pix')
        assert response.status_code == 200, response.get_json()
        body = response.get_json()
        assert body['payment_method'] == 'pix'
        assert [o['id'] for o in body['orders']] == [oid]
        assert body['orders'][0]['payment_method'] == 'pix'
        assert body['orders'][0]['total'] == '107.00'
        assert fake.calls == []  # cash não tinha cobrança p/ invalidar
        created = case.client.post('/api/payments/checkouts',
                                   headers=headers,
                                   json={'order_ids': [oid]})
    assert created.status_code == 201, created.get_json()
    assert fake.posts()[0]['billingType'] == 'PIX'
    assert fake.posts()[0]['value'] == 107.0
    with case.app.app_context():
        assert AsaasCheckoutPayment.query.one().state == 'pending'
        audit = AuditLog.query.filter_by(
            action='order.payment_method_changed').one()
        assert audit.actor_id == case.customer_id
        assert audit.diff['previous_payment_methods'] == {str(oid): 'cash'}
        assert audit.diff['new_payment_method'] == 'pix'
        assert audit.diff['order_ids'] == [oid]


def test_pix_consolidado_para_cartao_invalida_e_gera_individual(case):
    headers = case.auth('cliente@test.local')
    (oid,) = checkout(case, headers, 'pix')
    fake = FakeGateway()
    with patch('app.payments._api', side_effect=fake):
        created = case.client.post('/api/payments/checkouts',
                                   headers=headers,
                                   json={'order_ids': [oid]})
        assert created.status_code == 201
        old_external = 'pay_new_1'
        response = swap(case, headers, oid, 'card_online')
        assert response.status_code == 200, response.get_json()
        assert fake.deletes() == [f'/payments/{old_external}']
        card = case.client.post(f'/api/payments/orders/{oid}',
                                headers=headers, json={'order_ids': [oid]})
    assert card.status_code == 201, card.get_json()
    assert fake.posts()[-1]['billingType'] == 'CREDIT_CARD'
    assert fake.posts()[-1]['value'] == 107.0
    with case.app.app_context():
        assert AsaasCheckoutPayment.query.one().state == 'cancelled'
        pay = AsaasPayment.query.one()
        assert pay.state == 'pending' and pay.billing_type == 'CREDIT_CARD'
    assert order_state(case, oid)[0] == 'card_online'


def test_cartao_para_pix_invalida_e_gera_consolidado(case):
    headers = case.auth('cliente@test.local')
    (oid,) = checkout(case, headers, 'card_online')
    fake = FakeGateway()
    with patch('app.payments._api', side_effect=fake):
        card = case.client.post(f'/api/payments/orders/{oid}',
                                headers=headers, json={'order_ids': [oid]})
        assert card.status_code == 201
        response = swap(case, headers, oid, 'pix')
        assert response.status_code == 200, response.get_json()
        assert fake.deletes() == ['/payments/pay_new_1']
        # Linha individual cancelled não bloqueia o consolidado.
        created = case.client.post('/api/payments/checkouts',
                                   headers=headers,
                                   json={'order_ids': [oid]})
    assert created.status_code == 201, created.get_json()
    assert fake.posts()[-1]['billingType'] == 'PIX'
    with case.app.app_context():
        assert AsaasPayment.query.one().state == 'cancelled'
        assert AsaasCheckoutPayment.query.one().state == 'pending'


def test_pix_individual_para_cash_e_volta_para_pix(case):
    headers = case.auth('cliente@test.local')
    (oid,) = checkout(case, headers, 'pix')
    fake = FakeGateway()
    with patch('app.payments._api', side_effect=fake):
        created = case.client.post('/api/payments/checkouts',
                                   headers=headers,
                                   json={'order_ids': [oid]})
        assert created.status_code == 201
        assert swap(case, headers, oid, 'cash').status_code == 200
        assert fake.deletes() == ['/payments/pay_new_1']
        assert swap(case, headers, oid, 'pix').status_code == 200
        # Checkout morto é substituído (reemissão), sem duplicar.
        recreated = case.client.post('/api/payments/checkouts',
                                     headers=headers,
                                     json={'order_ids': [oid]})
    assert recreated.status_code == 201, recreated.get_json()
    with case.app.app_context():
        checkouts = AsaasCheckoutPayment.query.all()
        assert len(checkouts) == 1 and checkouts[0].state == 'pending'
        assert AsaasCheckoutOrder.query.count() == 1


# ─── Grupo multi-loja ────────────────────────────────────────────────

def test_grupo_multiloja_troca_inteiro_e_consolida(case):
    second_product = add_second_store(case)
    headers = case.auth('cliente@test.local')
    ids = checkout(case, headers, 'card_online',
                   [case.product_id, second_product])
    assert len(ids) == 2
    with case.app.app_context():
        refs = {db.session.get(Order, oid).checkout_ref for oid in ids}
        assert len(refs) == 1 and None not in refs
    fake = FakeGateway()
    with patch('app.payments._api', side_effect=fake):
        for oid in ids:  # cartão: uma cobrança individual por loja
            created = case.client.post(f'/api/payments/orders/{oid}',
                                       headers=headers,
                                       json={'order_ids': ids})
            assert created.status_code == 201, created.get_json()
        response = swap(case, headers, ids[1], 'pix')
        assert response.status_code == 200, response.get_json()
        assert [o['id'] for o in response.get_json()['orders']] == ids
        assert sorted(fake.deletes()) == [
            '/payments/pay_new_1', '/payments/pay_new_2']
        created = case.client.post('/api/payments/checkouts',
                                   headers=headers,
                                   json={'order_ids': ids})
    assert created.status_code == 201, created.get_json()
    assert fake.posts()[-1]['value'] == 164.0  # 107 + 57
    assert [order_state(case, oid)[0] for oid in ids] == ['pix', 'pix']
    with case.app.app_context():
        assert AuditLog.query.filter_by(
            action='order.payment_method_changed').count() == 2


def test_grupo_com_pedido_pago_nao_troca_nenhum(case):
    second_product = add_second_store(case)
    headers = case.auth('cliente@test.local')
    ids = checkout(case, headers, 'cash', [case.product_id, second_product])
    with case.app.app_context():
        db.session.get(Order, ids[1]).payment_status = 'paid'
        db.session.commit()
    with patch('app.payments._api') as api:
        response = swap(case, headers, ids[0], 'pix')
    assert response.status_code == 409
    assert response.get_json()['error'] == 'already_paid'
    assert response.get_json()['message']
    api.assert_not_called()
    assert [order_state(case, oid)[0] for oid in ids] == ['cash', 'cash']


def test_grupo_legado_por_vinculo_consolidado(case):
    """Pedido legado sem checkout_ref: grupo vem do vínculo consolidado."""
    second_product = add_second_store(case)
    headers = case.auth('cliente@test.local')
    ids = checkout(case, headers, 'pix', [case.product_id, second_product])
    fake = FakeGateway()
    with patch('app.payments._api', side_effect=fake):
        created = case.client.post('/api/payments/checkouts',
                                   headers=headers,
                                   json={'order_ids': ids})
        assert created.status_code == 201
        with case.app.app_context():
            for oid in ids:  # simula legado anterior à migration
                db.session.get(Order, oid).checkout_ref = None
            db.session.commit()
        response = swap(case, headers, ids[0], 'cash')
    assert response.status_code == 200, response.get_json()
    assert [o['id'] for o in response.get_json()['orders']] == ids
    assert [order_state(case, oid)[0] for oid in ids] == ['cash', 'cash']


# ─── Mínimo do cartão ────────────────────────────────────────────────

def test_troca_para_cartao_abaixo_do_minimo_409_estruturado(case):
    headers = case.auth('cliente@test.local')
    (oid,) = checkout(case, headers, 'pix')
    with case.app.app_context():
        order = db.session.get(Order, oid)
        order.subtotal = Decimal('9.40')
        order.total_amount = Decimal('16.40')  # subtotal c/ desconto + frete
        code = order.code
        db.session.commit()
    with patch('app.payments._api') as api:
        response = swap(case, headers, oid, 'card_online')
    assert response.status_code == 409
    body = response.get_json()
    assert body['error'] == 'card_minimum_not_met'
    assert body['code'] == 'card_minimum_not_met'
    assert body['minimum_amount'] == '20.00'
    assert body['orders'][0]['order_id'] == oid
    assert body['orders'][0]['code'] == code
    assert body['orders'][0]['amount'] == '16.40'
    assert body['orders'][0]['missing_amount'] == '3.60'
    assert 'R$ 20,00' in body['message']
    api.assert_not_called()  # antes de qualquer efeito
    assert order_state(case, oid)[0] == 'pix'
    with case.app.app_context():
        assert AuditLog.query.filter_by(
            action='order.payment_method_changed').count() == 0


# ─── Idempotência e estados ──────────────────────────────────────────

def test_mesmo_metodo_idempotente_sem_tocar_cobranca(case):
    headers = case.auth('cliente@test.local')
    (oid,) = checkout(case, headers, 'pix')
    fake = FakeGateway()
    with patch('app.payments._api', side_effect=fake):
        assert case.client.post('/api/payments/checkouts', headers=headers,
                                json={'order_ids': [oid]}).status_code == 201
        calls_before = len(fake.calls)
        response = swap(case, headers, oid, 'pix')
    assert response.status_code == 200
    assert len(fake.calls) == calls_before
    with case.app.app_context():
        assert AsaasCheckoutPayment.query.one().state == 'pending'
        assert AuditLog.query.filter_by(
            action='order.payment_method_changed').count() == 0


def test_estados_nao_trocaveis(case):
    headers = case.auth('cliente@test.local')
    (paid_id,) = checkout(case, headers, 'cash')
    (cancelled_id,) = checkout(case, headers, 'cash')
    (confirmed_id,) = checkout(case, headers, 'cash')
    with case.app.app_context():
        db.session.get(Order, paid_id).payment_status = 'paid'
        cancelled = db.session.get(Order, cancelled_id)
        cancelled.status = 'cancelled'
        db.session.get(Order, confirmed_id).status = 'confirmed'
        db.session.commit()
    paid = swap(case, headers, paid_id, 'pix')
    assert paid.status_code == 409
    assert paid.get_json()['error'] == 'already_paid'
    cancelled = swap(case, headers, cancelled_id, 'pix')
    assert cancelled.status_code == 409
    assert cancelled.get_json()['error'] == 'order_cancelled'
    confirmed = swap(case, headers, confirmed_id, 'pix')
    assert confirmed.status_code == 409
    assert confirmed.get_json()['error'] == 'order_not_exchangeable'


def test_metodo_invalido_e_idor_e_papeis(case):
    headers = case.auth('cliente@test.local')
    (oid,) = checkout(case, headers, 'cash')
    assert swap(case, headers, oid, 'boleto').status_code == 400
    assert case.client.post(f'/api/orders/{oid}/payment-method',
                            headers=headers, json={}).status_code == 400
    assert swap(case, headers, 999999, 'pix').status_code == 404
    with case.app.app_context():
        from werkzeug.security import generate_password_hash
        other = User(name='Outro', email='outro@test.local',
                     password_hash=generate_password_hash('Senha@123'),
                     role='customer')
        db.session.add(other)
        db.session.commit()
    other_headers = case.auth('outro@test.local')
    # Pedido alheio = inexistente (não vaza existência).
    assert swap(case, other_headers, oid, 'pix').status_code == 404
    # Loja/admin não trocam pelo cliente; sem login, 401.
    merchant = case.auth('loja@test.local')
    admin = case.auth('admin@test.local')
    assert swap(case, merchant, oid, 'pix').status_code == 403
    assert swap(case, admin, oid, 'pix').status_code == 403
    assert case.client.post(f'/api/orders/{oid}/payment-method',
                            json={'payment_method': 'pix'}).status_code == 401
    assert order_state(case, oid)[0] == 'cash'


# ─── Gateway: paga, falha best-effort, inconclusiva ─────────────────

def test_cobranca_constando_paga_no_gateway_409_sem_trocar(case):
    headers = case.auth('cliente@test.local')
    (oid,) = checkout(case, headers, 'pix')
    fake = FakeGateway()
    with patch('app.payments._api', side_effect=fake):
        assert case.client.post('/api/payments/orders/' + str(oid),
                                headers=headers, json={}).status_code == 201
        fake.remote['pay_new_1']['status'] = 'RECEIVED'
        response = swap(case, headers, oid, 'cash')
    assert response.status_code == 409
    assert response.get_json()['error'] == 'charge_already_paid'
    assert fake.deletes() == []
    method, _, payment_status = order_state(case, oid)
    assert method == 'pix' and payment_status == 'paid'  # sincronizado
    with case.app.app_context():
        assert AsaasPayment.query.one().state == 'paid'


def test_falha_gateway_best_effort_troca_e_marca_cancelada(case):
    headers = case.auth('cliente@test.local')
    (oid,) = checkout(case, headers, 'card_online')
    fake = FakeGateway()
    with patch('app.payments._api', side_effect=fake):
        assert case.client.post(f'/api/payments/orders/{oid}',
                                headers=headers,
                                json={'order_ids': [oid]}).status_code == 201
    with patch('app.payments._api',
               side_effect=GatewayError('timeout')):
        response = swap(case, headers, oid, 'cash')
    assert response.status_code == 200, response.get_json()
    with case.app.app_context():
        assert AsaasPayment.query.one().state == 'cancelled'
    assert order_state(case, oid)[0] == 'cash'


def test_cobranca_inconclusiva_bloqueia_troca(case):
    headers = case.auth('cliente@test.local')
    (oid,) = checkout(case, headers, 'pix')
    with case.app.app_context():
        db.session.add(AsaasPayment(
            order_id=oid, external_id=None, state='unknown',
            billing_type='PIX', amount=107))
        db.session.commit()
    with patch('app.payments._api') as api:
        response = swap(case, headers, oid, 'cash')
    assert response.status_code == 409
    assert response.get_json()['error'] == 'charge_state_review'
    api.assert_not_called()
    assert order_state(case, oid)[0] == 'pix'


# ─── Webhook/refresh da cobrança antiga ─────────────────────────────

def test_webhook_cobranca_antiga_paga_cai_em_revisao(case):
    headers = case.auth('cliente@test.local')
    (oid,) = checkout(case, headers, 'pix')
    fake = FakeGateway()
    with patch('app.payments._api', side_effect=fake):
        assert case.client.post(f'/api/payments/orders/{oid}',
                                headers=headers, json={}).status_code == 201
        assert swap(case, headers, oid, 'cash').status_code == 200
    # Eco do DELETE: não cancela o pedido vivo no método novo.
    deleted = webhook(case, 'PAYMENT_DELETED', 'evt_del', 'pay_new_1', 107)
    assert deleted.status_code == 200
    assert order_state(case, oid) == ('cash', 'pending', 'pending')
    # Cobrança antiga paga depois: revisão, pedido NÃO marcado pago.
    received = webhook(case, 'PAYMENT_RECEIVED', 'evt_pay', 'pay_new_1', 107)
    assert received.status_code == 200
    assert received.get_json().get('review') is True
    assert order_state(case, oid) == ('cash', 'pending', 'pending')
    with case.app.app_context():
        assert AsaasPayment.query.one().state == 'paid_after_cancel_review'
    # Estorno dessa cobrança também não cancela o pedido.
    refunded = webhook(case, 'PAYMENT_REFUNDED', 'evt_ref', 'pay_new_1', 107)
    assert refunded.status_code == 200
    assert order_state(case, oid) == ('cash', 'pending', 'pending')
    with case.app.app_context():
        assert AsaasPayment.query.one().state == 'refunded'


def test_webhook_consolidado_antigo_pago_cai_em_revisao(case):
    second_product = add_second_store(case)
    headers = case.auth('cliente@test.local')
    ids = checkout(case, headers, 'pix', [case.product_id, second_product])
    fake = FakeGateway()
    with patch('app.payments._api', side_effect=fake):
        assert case.client.post('/api/payments/checkouts', headers=headers,
                                json={'order_ids': ids}).status_code == 201
        assert swap(case, headers, ids[0], 'cash').status_code == 200
    received = webhook(case, 'PAYMENT_RECEIVED', 'evt_old', 'pay_new_1', 164)
    assert received.status_code == 200
    assert received.get_json().get('review') is True
    assert [order_state(case, oid) for oid in ids] == [
        ('cash', 'pending', 'pending')] * 2
    with case.app.app_context():
        assert AsaasCheckoutPayment.query.one().state == \
            'paid_after_cancel_review'


def test_refresh_cobranca_antiga_nao_marca_pago(case):
    headers = case.auth('cliente@test.local')
    (oid,) = checkout(case, headers, 'pix')
    fake = FakeGateway()
    with patch('app.payments._api', side_effect=fake):
        assert case.client.post(f'/api/payments/orders/{oid}',
                                headers=headers, json={}).status_code == 201
        assert swap(case, headers, oid, 'cash').status_code == 200
        fake.remote['pay_new_1']['status'] = 'RECEIVED'
        response = case.client.post(f'/api/payments/orders/{oid}/refresh',
                                    headers=headers)
    assert response.status_code == 200
    assert response.get_json()['state'] == 'paid_after_cancel_review'
    assert response.get_json()['order_payment_status'] == 'pending'
    assert order_state(case, oid) == ('cash', 'pending', 'pending')


# ─── Expiração e liquidação após troca ──────────────────────────────

def test_expiracao_conta_da_troca_nao_da_criacao(case):
    headers = case.auth('cliente@test.local')
    (oid,) = checkout(case, headers, 'cash')
    with case.app.app_context():
        # Cash antigo (além do prazo online de 30min) trocado p/ pix.
        db.session.get(Order, oid).created_at = utcnow() - timedelta(hours=2)
        db.session.commit()
    assert swap(case, headers, oid, 'pix').status_code == 200
    result = case.app.test_cli_runner().invoke(args=['expire-orders'])
    assert result.exit_code == 0, result.output
    assert order_state(case, oid) == ('pix', 'pending', 'pending')


def test_split_de_cobranca_cancelada_nao_bloqueia_liquidacao(case):
    from app.api.routes import _settle_block_reason
    from app.models import Transaction
    headers = case.auth('cliente@test.local')
    (oid,) = checkout(case, headers, 'cash')
    with case.app.app_context():
        order = db.session.get(Order, oid)
        order.status = 'delivered'
        order.payment_status = 'paid'
        db.session.add(AsaasPayment(
            order_id=oid, external_id='pay_old', state='cancelled',
            billing_type='CREDIT_CARD', amount=107,
            split_wallet_id='wallet_test'))
        db.session.commit()
        tx = Transaction.query.filter_by(
            order_id=oid, type='store_receivable').one()
        assert _settle_block_reason(tx) is None
