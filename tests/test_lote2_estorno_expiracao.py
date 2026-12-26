"""Lote 2 da auditoria SyncroWay: estorno, expiração, reemissão,
revisão, cupom e mínimo de cartão no checkout."""
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
import test_sprint2 as fixture_module
from app.extensions import db
from app.models import (AsaasCheckoutOrder, AsaasCheckoutPayment,
                        AsaasCustomer, AsaasPayment, AuditLog, Coupon,
                        Order, Product, Transaction, User)
from app.payments import GatewayError
from app.refunds import _allocate
from app.utils import utcnow


@pytest.fixture
def case():
    c = fixture_module.Sprint2TestCase(methodName='runTest')
    c.setUp()
    c.app.config['DELIVERY_FEE_FROM_CLIENT'] = False
    c.app.config['DELIVERY_FEE_PER_STORE'] = '7'
    yield c
    c.tearDown()


def checkout(c, method='pix', coupon=None):
    c.app.config['ASAAS_ENABLED'] = method != 'cash'
    headers = c.auth('cliente@test.local')
    c.client.post('/api/cart/items', headers=headers,
                  json={'product_id': c.product_id, 'quantity': 1})
    body = {'address': 'Rua teste', 'payment_method': method}
    if coupon:
        body['coupon_code'] = coupon
    result = c.client.post('/api/checkout', headers=headers, json=body)
    assert result.status_code == 201, result.get_json()
    return headers, result.get_json()['id']


def marker(c, oid, state='pending', amount=107, age_hours=0):
    with c.app.app_context():
        pay = AsaasPayment(order_id=oid, external_id='pay_test',
                           state=state, billing_type='PIX', amount=amount)
        db.session.add(pay)
        db.session.commit()
        if age_hours:
            pay.created_at = utcnow() - timedelta(hours=age_hours)
            db.session.commit()
        return pay.id


def webhook(c, name, eid, value=107, pid='pay_test', **extra):
    payment = {'id': pid, 'value': value}
    payment.update(extra)
    return c.client.post(
        '/api/webhooks/asaas',
        headers={'asaas-access-token': 'test-webhook-token'},
        json={'id': eid, 'event': name, 'payment': payment})


def paid_order(c):
    headers, oid = checkout(c, 'pix')
    marker(c, oid)
    assert webhook(c, 'PAYMENT_RECEIVED', 'evt_paid').status_code == 200
    return headers, oid


def admin(c):
    return c.auth('admin@test.local')


# 1. Estorno ---------------------------------------------------------------

def test_estorno_parcial_reduz_ledger_e_valida_saldo(case):
    _, oid = paid_order(case)
    with patch('app.payments._api', return_value={'id': 'pay_test'}) as api:
        r = case.client.post(f'/api/admin/orders/{oid}/refund',
                             headers={**admin(case),
                                      'Idempotency-Key': 'k1'},
                             json={'amount': '10.70', 'reason': 'avaria'})
        assert r.status_code == 201, r.get_json()
        assert api.call_args.args[:2] == ('POST', '/payments/pay_test/refund')
        # Idempotência: mesma chave não chama o gateway de novo.
        r2 = case.client.post(f'/api/admin/orders/{oid}/refund',
                              headers={**admin(case),
                                       'Idempotency-Key': 'k1'},
                              json={'amount': '10.70'})
        assert r2.status_code == 200 and api.call_count == 1
        # Acima do saldo: 422 sem chamar gateway.
        r3 = case.client.post(f'/api/admin/orders/{oid}/refund',
                              headers=admin(case), json={'amount': '999'})
        assert r3.status_code == 422 and api.call_count == 1
    with case.app.app_context():
        order = db.session.get(Order, oid)
        assert order.refunded_amount == Decimal('10.70')
        assert order.payment_status == 'paid'  # parcial mantém pago
        amounts = {tx.type: tx.amount for tx in order.transactions
                   if tx.type != 'refund'}
        assert amounts == {'commission': Decimal('10.80'),
                           'store_receivable': Decimal('79.20'),
                           'delivery_fee': Decimal('6.30')}
        refund_tx = [tx for tx in order.transactions
                     if tx.type == 'refund']
        assert len(refund_tx) == 1
        assert refund_tx[0].amount == Decimal('-10.70')
        assert AsaasPayment.query.one().state == 'partially_refunded'
        assert AuditLog.query.filter_by(action='order.refund').count() == 1


def test_estorno_total_cancela_e_devolve_estoque(case):
    _, oid = paid_order(case)
    with patch('app.payments._api', return_value={}):
        r = case.client.post(f'/api/admin/orders/{oid}/refund',
                             headers=admin(case), json={})
    assert r.status_code == 201, r.get_json()
    with case.app.app_context():
        order = db.session.get(Order, oid)
        assert order.payment_status == 'refunded'
        assert order.status == 'cancelled' and order.stock_returned
        assert db.session.get(Product, case.product_id).stock == 10
        assert AsaasPayment.query.one().state == 'refunded'


def test_estorno_com_liquidada_gera_ajuste(case):
    _, oid = paid_order(case)
    with case.app.app_context():
        order = db.session.get(Order, oid)
        order.status = 'delivered'
        commission = [tx for tx in order.transactions
                      if tx.type == 'commission'][0]
        commission_id = commission.id
        db.session.commit()
    case.app.config['MANUAL_SETTLE_ALLOWED'] = True
    r = case.client.patch(
        f'/api/admin/transactions/{commission_id}/settle',
        headers=admin(case))
    assert r.status_code == 200, r.get_json()
    with patch('app.payments._api', return_value={}):
        r = case.client.post(f'/api/admin/orders/{oid}/refund',
                             headers=admin(case), json={})
    assert r.status_code == 201
    with case.app.app_context():
        order = db.session.get(Order, oid)
        assert order.status == 'delivered'  # entregue não cancela
        commission = db.session.get(Transaction, commission_id)
        assert commission.status == 'settled'
        assert commission.amount == Decimal('12.00')  # original intacto
        adjustments = [tx for tx in order.transactions
                       if tx.reference_type == 'refund_adjustment']
        assert len(adjustments) == 1
        assert adjustments[0].amount == Decimal('-12.00')
        assert adjustments[0].status == 'settled'


def test_estorno_timeout_inconclusivo_e_recusa_4xx(case):
    _, oid = paid_order(case)
    with patch('app.payments._api',
               side_effect=GatewayError('timeout')):
        r = case.client.post(f'/api/admin/orders/{oid}/refund',
                             headers=admin(case), json={'amount': '10'})
    assert r.status_code == 502
    with patch('app.payments._api',
               side_effect=GatewayError('HTTP 400', status=400)):
        r = case.client.post(f'/api/admin/orders/{oid}/refund',
                             headers=admin(case), json={'amount': '10'})
    assert r.status_code == 422
    with case.app.app_context():
        order = db.session.get(Order, oid)
        assert order.refunded_amount == 0
        assert not [tx for tx in order.transactions if tx.type == 'refund']


def test_estorno_cash_manual_exige_motivo(case):
    _, oid = checkout(case, 'cash')
    with case.app.app_context():
        order = db.session.get(Order, oid)
        order.payment_status = 'paid'
        db.session.commit()
    r = case.client.post(f'/api/admin/orders/{oid}/refund',
                         headers=admin(case), json={'amount': '20'})
    assert r.status_code == 400
    r = case.client.post(f'/api/admin/orders/{oid}/refund',
                         headers=admin(case),
                         json={'amount': '20', 'reason': 'devolução balcão'})
    assert r.status_code == 201, r.get_json()
    with case.app.app_context():
        assert db.session.get(Order, oid).refunded_amount == Decimal('20')
        log = AuditLog.query.filter_by(action='order.refund').one()
        assert log.actor_id == case.admin_id
        assert log.diff['reason'] == 'devolução balcão'


def test_webhook_estorno_parcial_reconcilia_sem_duplicar(case):
    _, oid = paid_order(case)
    with patch('app.payments._api', return_value={}):
        case.client.post(f'/api/admin/orders/{oid}/refund',
                         headers=admin(case), json={'amount': '10.70'})
    # Eco do gateway com o acumulado: delta zero, sem duplicar.
    assert webhook(case, 'PAYMENT_PARTIALLY_REFUNDED', 'evt_ref1',
                   refundedValue=10.70).status_code == 200
    # Estorno feito direto no painel Asaas: delta reconcilia.
    assert webhook(case, 'PAYMENT_PARTIALLY_REFUNDED', 'evt_ref2',
                   refundedValue=21.40).status_code == 200
    with case.app.app_context():
        order = db.session.get(Order, oid)
        assert order.refunded_amount == Decimal('21.40')
        assert len([tx for tx in order.transactions
                    if tx.type == 'refund']) == 2
        assert AsaasPayment.query.one().state == 'partially_refunded'


def test_webhook_chargeback_estado_proprio(case):
    _, oid = paid_order(case)
    assert webhook(case, 'PAYMENT_CHARGEBACK_REQUESTED',
                   'evt_cb').status_code == 200
    with case.app.app_context():
        order = db.session.get(Order, oid)
        assert order.payment_status == 'chargeback'
        assert order.status == 'cancelled'
        assert db.session.get(Product, case.product_id).stock == 10
        assert AsaasPayment.query.one().state == 'chargeback'
        assert [tx for tx in order.transactions if tx.type == 'refund']
    # RECEIVED atrasado não ressuscita.
    webhook(case, 'PAYMENT_RECEIVED', 'evt_late')
    with case.app.app_context():
        assert db.session.get(Order, oid).payment_status == 'chargeback'


# 2. Expiração -------------------------------------------------------------

def test_expira_cobranca_vencida_e_cash_devolve_cupom(case):
    with case.app.app_context():
        db.session.add(Coupon(code='EXP10', description='10%',
                              type='percentage', value=10,
                              applies_to='products'))
        db.session.commit()
    _, oid = checkout(case, 'pix', coupon='EXP10')  # total 97
    marker(case, oid, state='overdue', amount=97, age_hours=49)
    _, cash_oid = checkout(case, 'cash')
    with case.app.app_context():
        db.session.get(Order, cash_oid).created_at = \
            utcnow() - timedelta(hours=25)
        assert Coupon.query.one().used_count == 1
        db.session.commit()
    with patch('app.payments._api', return_value={'deleted': True}) as api:
        result = case.app.test_cli_runner().invoke(args=['expire-orders'])
    assert result.exit_code == 0, result.output
    assert ('DELETE', '/payments/pay_test') in \
        [call.args[:2] for call in api.call_args_list]
    with case.app.app_context():
        assert db.session.get(Order, oid).status == 'cancelled'
        assert db.session.get(Order, cash_oid).status == 'cancelled'
        assert db.session.get(Product, case.product_id).stock == 10
        assert Coupon.query.one().used_count == 0


def test_expira_sem_cobranca_por_order_payment_minutes(case):
    _, oid = checkout(case, 'pix')
    with case.app.app_context():
        db.session.get(Order, oid).created_at = \
            utcnow() - timedelta(minutes=31)
        db.session.commit()
    result = case.app.test_cli_runner().invoke(args=['expire-orders'])
    assert result.exit_code == 0
    with case.app.app_context():
        assert db.session.get(Order, oid).status == 'cancelled'


# 3. Reemissão -------------------------------------------------------------

def test_reemite_cobranca_individual_vencida(case):
    headers, oid = checkout(case, 'pix')
    marker(case, oid, state='overdue')
    with case.app.app_context():
        db.session.add(AsaasCustomer(user_id=case.customer_id,
                                     external_id='cus_test'))
        db.session.commit()

    def fake_api(method, path, payload=None):
        if method == 'GET':
            return {'status': 'OVERDUE'}
        if method == 'DELETE':
            return {'deleted': True}
        return {'id': 'pay_new', 'invoiceUrl': 'https://x'}

    with patch('app.payments._api', side_effect=fake_api):
        r = case.client.post(f'/api/payments/orders/{oid}',
                             headers=headers, json={})
    assert r.status_code == 201, r.get_json()
    assert r.get_json()['state'] == 'pending'
    with case.app.app_context():
        pay = AsaasPayment.query.one()
        assert pay.external_id == 'pay_new'


def test_reemite_checkout_consolidado_vencido(case):
    headers, oid = checkout(case, 'pix')
    with case.app.app_context():
        row = AsaasCheckoutPayment(customer_id=case.customer_id, amount=107,
                                   state='overdue',
                                   external_id='pay_checkout')
        db.session.add(row)
        db.session.flush()
        db.session.add(AsaasCheckoutOrder(
            checkout_id=row.id, order_id=oid, store_id=case.store_id,
            store_subtotal=100, store_payout=88, platform_commission=12,
            delivery_fee=7))
        db.session.add(AsaasCustomer(user_id=case.customer_id,
                                     external_id='cus_test'))
        db.session.commit()

    def fake_api(method, path, payload=None):
        if method == 'GET':
            return {'status': 'OVERDUE'}
        if method == 'DELETE':
            return {'deleted': True}
        return {'id': 'pay_checkout_new', 'invoiceUrl': 'https://x'}

    with patch('app.payments._api', side_effect=fake_api):
        r = case.client.post('/api/payments/checkouts', headers=headers,
                             json={'order_ids': [oid]})
    assert r.status_code == 201, r.get_json()
    with case.app.app_context():
        assert AsaasCheckoutPayment.query.one().external_id == \
            'pay_checkout_new'


# 4. Estados de revisão ----------------------------------------------------

def test_revisao_lista_e_resolve_confirm_paid_e_cancel(case):
    _, oid = checkout(case, 'pix')
    pay_id = marker(case, oid, state='gateway_review')
    r = case.client.get('/api/admin/payments/review', headers=admin(case))
    assert r.status_code == 200
    assert r.get_json()['count'] == 1
    assert r.get_json()['items'][0]['state'] == 'gateway_review'
    # Valor divergente não confirma.
    r = case.client.post(
        f'/api/admin/payments/review/individual/{pay_id}/resolve',
        headers=admin(case),
        json={'action': 'confirm_paid', 'confirmed_amount': '100'})
    assert r.status_code == 422
    r = case.client.post(
        f'/api/admin/payments/review/individual/{pay_id}/resolve',
        headers=admin(case),
        json={'action': 'confirm_paid', 'confirmed_amount': '107',
              'reason': 'conferido no Asaas'})
    assert r.status_code == 200, r.get_json()
    with case.app.app_context():
        assert db.session.get(Order, oid).payment_status == 'paid'
        assert AuditLog.query.filter_by(
            action='payment.review_resolve').count() == 1


def test_revisao_cancel_e_reissue(case):
    headers, oid = checkout(case, 'pix')
    pay_id = marker(case, oid, state='unknown')
    with patch('app.payments._api',
               side_effect=lambda m, p, payload=None:
               {'status': 'PENDING'} if m == 'GET' else {'deleted': True}):
        r = case.client.post(
            f'/api/admin/payments/review/individual/{pay_id}/resolve',
            headers=admin(case), json={'action': 'reissue'})
    assert r.status_code == 200, r.get_json()
    with case.app.app_context():
        assert AsaasPayment.query.count() == 0  # pronto p/ nova cobrança
        assert db.session.get(Order, oid).status == 'pending'


# 5. Cupom -----------------------------------------------------------------

def test_cupom_de_servicos_nao_desconta_produto(case):
    with case.app.app_context():
        db.session.add(Coupon(code='SERV10', description='serviço',
                              type='percentage', value=10,
                              applies_to='services'))
        db.session.commit()
    headers = case.auth('cliente@test.local')
    case.client.post('/api/cart/items', headers=headers,
                     json={'product_id': case.product_id, 'quantity': 1})
    r = case.client.post('/api/coupons/validate', headers=headers,
                         json={'code': 'SERV10'})
    assert r.status_code == 400
    r = case.client.post('/api/checkout', headers=headers, json={
        'address': 'Rua', 'payment_method': 'cash',
        'coupon_code': 'SERV10'})
    assert r.status_code == 400
    with case.app.app_context():
        assert Order.query.count() == 0
        assert db.session.get(Product, case.product_id).stock == 10


def test_rateio_cupom_exato_sem_negativo():
    shares = _allocate(Decimal('0.02'),
                       [Decimal('33.33')] * 3)
    assert sum(shares) == Decimal('0.02')
    assert all(s >= 0 for s in shares)
    shares = _allocate(Decimal('10.00'),
                       [Decimal('1'), Decimal('999')])
    assert sum(shares) == Decimal('10.00')


# 6. Mínimo cartão no checkout --------------------------------------------

def test_minimo_cartao_no_checkout_sem_reservar_estoque(case):
    with case.app.app_context():
        db.session.get(Product, case.product_id).price = Decimal('10')
        db.session.commit()
    case.app.config['ASAAS_ENABLED'] = True
    headers = case.auth('cliente@test.local')
    case.client.post('/api/cart/items', headers=headers,
                     json={'product_id': case.product_id, 'quantity': 1})
    r = case.client.post('/api/checkout', headers=headers, json={
        'address': 'Rua', 'payment_method': 'card_online'})
    assert r.status_code == 422, r.get_json()
    assert r.get_json()['code'] == 'card_minimum_not_met'
    with case.app.app_context():
        assert Order.query.count() == 0
        assert db.session.get(Product, case.product_id).stock == 10


# 7. Reconciliação individual coerente ------------------------------------

def test_reconcile_cancelado_pago_vai_para_revisao(case):
    headers, oid = checkout(case, 'pix')
    marker(case, oid)
    assert case.client.post(f'/api/orders/{oid}/cancel',
                            headers=headers).status_code == 200
    with patch('app.payments._api', return_value={
            'externalReference': f'sw-order-{oid}', 'value': 107,
            'status': 'RECEIVED'}):
        r = case.client.post(
            f'/api/admin/payments/orders/{oid}/reconcile',
            headers=admin(case), json={})
    assert r.status_code == 200, r.get_json()
    with case.app.app_context():
        order = db.session.get(Order, oid)
        assert order.payment_status == 'pending'  # não paid direto
        assert AsaasPayment.query.one().state == 'paid_after_cancel_review'
