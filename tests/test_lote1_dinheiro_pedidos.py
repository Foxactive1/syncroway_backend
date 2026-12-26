"""Lote 1 da auditoria SyncroWay: dinheiro/pedidos."""
from decimal import Decimal
from unittest.mock import patch

import pytest
import test_sprint2 as fixture_module
from app.extensions import db
from app.models import (Appointment, AsaasCheckoutOrder, AsaasCheckoutPayment,
                        AsaasCustomer, AsaasPayment, AuditLog, Coupon,
                        CouponRedemption, Delivery, Order, Product,
                        RefreshToken, Service, ServiceProviderProfile,
                        Transaction, User)


@pytest.fixture
def case():
    c = fixture_module.Sprint2TestCase(methodName='runTest')
    c.setUp()
    c.app.config['DELIVERY_FEE_FROM_CLIENT'] = False
    c.app.config['DELIVERY_FEE_PER_STORE'] = '7'
    yield c
    c.tearDown()


def checkout(c, method='cash'):
    c.app.config['ASAAS_ENABLED'] = method != 'cash'
    headers = c.auth('cliente@test.local')
    c.client.post('/api/cart/items', headers=headers,
                  json={'product_id': c.product_id, 'quantity': 1})
    result = c.client.post('/api/checkout', headers=headers, json={
        'address': 'Rua teste', 'payment_method': method})
    assert result.status_code == 201, result.get_json()
    return headers, result.get_json()['id']


def webhook(c, name, eid, value=107, pid='pay_test'):
    return c.client.post(
        '/api/webhooks/asaas',
        headers={'asaas-access-token': 'test-webhook-token'},
        json={'id': eid, 'event': name,
              'payment': {'id': pid, 'value': value}})


def marker(c, oid, state='pending', split_wallet=None):
    with c.app.app_context():
        db.session.add(AsaasPayment(
            order_id=oid, external_id='pay_test', state=state,
            billing_type='PIX', amount=107, split_wallet_id=split_wallet))
        db.session.commit()


# 1. Dupla cobrança entre fluxos -------------------------------------------

def test_individual_recusa_vinculo_consolidado_vivo(case):
    headers, oid = checkout(case, 'pix')
    with case.app.app_context():
        checkout_row = AsaasCheckoutPayment(
            customer_id=case.customer_id, amount=107, state='pending',
            external_id='pay_checkout')
        db.session.add(checkout_row)
        db.session.flush()
        db.session.add(AsaasCheckoutOrder(
            checkout_id=checkout_row.id, order_id=oid,
            store_id=case.store_id, store_subtotal=100, store_payout=88,
            platform_commission=12, delivery_fee=7))
        db.session.add(AsaasCustomer(user_id=case.customer_id,
                                     external_id='cus_test'))
        db.session.commit()
    response = case.client.post(f'/api/payments/orders/{oid}',
                                headers=headers, json={})
    assert response.status_code == 409
    with case.app.app_context():
        assert AsaasPayment.query.count() == 0


def test_consolidado_recusa_cobranca_individual(case):
    headers, oid = checkout(case, 'pix')
    marker(case, oid)
    response = case.client.post('/api/payments/checkouts', headers=headers,
                                json={'order_ids': [oid]})
    assert response.status_code == 409


# 2. Cancelamento unificado -------------------------------------------------

def test_loja_cancela_com_cobranca_viva_devolve_e_invalida(case):
    _, oid = checkout(case, 'pix')
    marker(case, oid)
    merchant = case.auth('loja@test.local')
    with patch('app.payments._api', return_value={'deleted': True}) as api:
        response = case.client.patch(
            f'/api/merchant/orders/{oid}', headers=merchant,
            json={'status': 'cancelled', 'reason': 'sem estoque'})
    assert response.status_code == 200, response.get_json()
    assert api.call_args.args[:2] == ('DELETE', '/payments/pay_test')
    with case.app.app_context():
        order = db.session.get(Order, oid)
        assert order.status == 'cancelled' and order.stock_returned
        assert db.session.get(Product, case.product_id).stock == 10
        assert AsaasPayment.query.one().state == 'cancelled'
        assert all(tx.status == 'failed' for tx in order.transactions)


def test_loja_nao_cancela_pedido_pago(case):
    _, oid = checkout(case, 'pix')
    marker(case, oid)
    assert webhook(case, 'PAYMENT_RECEIVED', 'evt_paid').status_code == 200
    merchant = case.auth('loja@test.local')
    response = case.client.patch(f'/api/merchant/orders/{oid}',
                                 headers=merchant,
                                 json={'status': 'cancelled'})
    assert response.status_code == 409
    with case.app.app_context():
        assert db.session.get(Order, oid).status != 'cancelled'
        assert db.session.get(Product, case.product_id).stock == 9


def test_cliente_cancela_com_cobranca_e_cupom_volta(case):
    with case.app.app_context():
        db.session.add(Coupon(code='VOLTA10', description='10%', type='percentage',
                              value=Decimal('10'), min_order_value=0,
                              per_user_limit=1, used_count=0))
        db.session.commit()
    case.app.config['ASAAS_ENABLED'] = True
    headers = case.auth('cliente@test.local')
    case.client.post('/api/cart/items', headers=headers,
                     json={'product_id': case.product_id, 'quantity': 1})
    result = case.client.post('/api/checkout', headers=headers, json={
        'address': 'Rua', 'payment_method': 'pix', 'coupon_code': 'VOLTA10'})
    assert result.status_code == 201, result.get_json()
    oid = result.get_json()['id']
    marker(case, oid)
    with patch('app.payments._api', return_value={'deleted': True}):
        assert case.client.post(f'/api/orders/{oid}/cancel',
                                headers=headers).status_code == 200
    with case.app.app_context():
        assert Coupon.query.one().used_count == 0
        assert db.session.get(Product, case.product_id).stock == 10
    # Limite por usuário liberado: consegue usar o cupom de novo.
    case.client.post('/api/cart/items', headers=headers,
                     json={'product_id': case.product_id, 'quantity': 1})
    again = case.client.post('/api/checkout', headers=headers, json={
        'address': 'Rua', 'payment_method': 'pix', 'coupon_code': 'VOLTA10'})
    assert again.status_code == 201, again.get_json()


# 3. Webhook: máquina de estados -------------------------------------------

def test_webhook_overdue_e_deleted_apos_pago_nao_regridem(case):
    _, oid = checkout(case, 'pix')
    marker(case, oid)
    assert webhook(case, 'PAYMENT_RECEIVED', 'e1').status_code == 200
    assert webhook(case, 'PAYMENT_OVERDUE', 'e2').status_code == 200
    assert webhook(case, 'PAYMENT_DELETED', 'e3').status_code == 200
    with case.app.app_context():
        order = db.session.get(Order, oid)
        assert order.payment_status == 'paid'
        assert order.status != 'cancelled'
        assert AsaasPayment.query.one().state == 'paid'
        assert db.session.get(Product, case.product_id).stock == 9


def test_webhook_refunded_em_pendente_libera_estoque_e_cancela(case):
    _, oid = checkout(case, 'pix')
    marker(case, oid)
    assert webhook(case, 'PAYMENT_REFUNDED', 'e1').status_code == 200
    with case.app.app_context():
        order = db.session.get(Order, oid)
        assert order.status == 'cancelled'
        assert order.payment_status == 'refunded'
        assert db.session.get(Product, case.product_id).stock == 10
        assert all(tx.status == 'failed' for tx in order.transactions)


def test_webhook_received_nao_apaga_partial_refund_review(case):
    _, oid = checkout(case, 'pix')
    marker(case, oid, state='partial_refund_review')
    assert webhook(case, 'PAYMENT_RECEIVED', 'e1').status_code == 200
    with case.app.app_context():
        assert AsaasPayment.query.one().state == 'partial_refund_review'
        assert db.session.get(Order, oid).payment_status == 'paid'


def test_webhook_valor_nao_numerico_e_deleted_em_rota_nao_500(case):
    _, oid = checkout(case, 'pix')
    marker(case, oid)
    response = webhook(case, 'PAYMENT_RECEIVED', 'e1', value='abc')
    assert response.status_code == 200
    assert response.get_json().get('ignored') is True
    with case.app.app_context():
        order = db.session.get(Order, oid)
        order.status = 'out_for_delivery'
        order.delivery.status = 'picked_up'
        db.session.commit()
    response = webhook(case, 'PAYMENT_DELETED', 'e2')
    assert response.status_code == 200
    with case.app.app_context():
        assert AsaasPayment.query.one().state == 'cancel_review'
        assert db.session.get(Order, oid).status == 'out_for_delivery'


# 4. Serviço ----------------------------------------------------------------

def test_concluir_agendamento_conclui_pedido_e_gera_ledger(case):
    with case.app.app_context():
        provider = User(name='Prestador', email='prestador@test.local',
                        password_hash='x', role='provider')
        db.session.add(provider)
        db.session.flush()
        db.session.add(ServiceProviderProfile(user_id=provider.id))
        service = Service(provider_id=provider.id, store_id=case.store_id,
                          category_id=case.category_id, title='Corte',
                          price=Decimal('50'), pricing_model='fixed',
                          duration_minutes=30)
        db.session.add(service)
        db.session.flush()
        from datetime import timedelta
        from app.utils import utcnow
        appt = Appointment(customer_id=case.customer_id,
                           service_id=service.id, provider_id=provider.id,
                           scheduled_at=utcnow() + timedelta(days=1),
                           status='confirmed')
        db.session.add(appt)
        db.session.commit()
        appt_id, provider_id = appt.id, provider.id
    merchant = case.auth('loja@test.local')
    response = case.client.patch(
        f'/api/merchant/appointments/{appt_id}', headers=merchant,
        json={'status': 'completed'})
    assert response.status_code == 200, response.get_json()
    with case.app.app_context():
        appt = db.session.get(Appointment, appt_id)
        order = db.session.get(Order, appt.order_id)
        assert order.status == 'completed'
        assert order.payment_status == 'paid'
        types = {tx.type for tx in order.transactions}
        assert types == {'commission', 'provider_receivable'}
        profile = ServiceProviderProfile.query.filter_by(
            user_id=provider_id).one()
        assert profile.completed_jobs == 1


# 5. Motorista / cash --------------------------------------------------------

def test_motorista_cash_exige_ready_e_confirmacao(case):
    _, oid = checkout(case, 'cash')
    driver = case.auth('motorista@test.local')
    with case.app.app_context():
        delivery_id = Delivery.query.filter_by(order_id=oid).one().id
    assert case.client.post(
        f'/api/driver/deliveries/{delivery_id}/accept',
        headers=driver).status_code == 200
    # Sem ready não coleta.
    assert case.client.patch(
        f'/api/driver/deliveries/{delivery_id}', headers=driver,
        json={'status': 'picked_up'}).status_code == 409
    merchant = case.auth('loja@test.local')
    for status in ('confirmed', 'ready'):
        assert case.client.patch(
            f'/api/merchant/orders/{oid}', headers=merchant,
            json={'status': status}).status_code == 200
    assert case.client.patch(
        f'/api/driver/deliveries/{delivery_id}', headers=driver,
        json={'status': 'picked_up'}).status_code == 200
    # Sem confirmar o dinheiro não entrega.
    refused = case.client.patch(
        f'/api/driver/deliveries/{delivery_id}', headers=driver,
        json={'status': 'delivered'})
    assert refused.status_code == 409
    assert refused.get_json()['code'] == 'cash_confirmation_required'
    assert case.client.patch(
        f'/api/driver/deliveries/{delivery_id}', headers=driver,
        json={'status': 'delivered',
              'cash_received': True}).status_code == 200
    with case.app.app_context():
        order = db.session.get(Order, oid)
        delivery = db.session.get(Delivery, delivery_id)
        assert order.payment_status == 'paid'
        assert delivery.cash_received_at is not None
        assert delivery.cash_received_by_id == case.driver_id
        assert AuditLog.query.filter_by(action='cash.received').count() == 1
    dashboard = case.client.get('/api/driver/dashboard?period=30d',
                                headers=driver).get_json()
    assert dashboard['earnings']['period'] == 7.0


def test_assign_recusa_pedido_cancelado(case):
    headers, oid = checkout(case, 'cash')
    assert case.client.post(f'/api/orders/{oid}/cancel',
                            headers=headers).status_code == 200
    admin = case.auth('admin@test.local')
    with case.app.app_context():
        delivery_id = Delivery.query.filter_by(order_id=oid).one().id
    assert case.client.post(
        f'/api/admin/deliveries/{delivery_id}/assign', headers=admin,
        json={'driver_id': case.driver_id}).status_code == 409


# 6. Rotas 500 ----------------------------------------------------------------

def test_admin_cria_usuario_e_troca_role(case):
    admin = case.auth('admin@test.local')
    created = case.client.post('/api/admin/users', headers=admin, json={
        'name': 'Novo', 'email': 'novo@test.local',
        'password': 'Senha@123', 'role': 'customer'})
    assert created.status_code == 201, created.get_json()
    user_id = created.get_json()['id']
    assert case.client.patch(f'/api/admin/users/{user_id}', headers=admin,
                             json={'role': 'merchant'}).status_code == 200
    assert case.client.post('/api/admin/users', headers=admin, json={
        'name': 'X', 'email': 'x@test.local', 'password': 'Senha@123',
        'role': 'invalido'}).status_code == 400


def test_provider_cria_servico(case):
    with case.app.app_context():
        from werkzeug.security import generate_password_hash
        provider = User(name='Prestador', email='prestador@test.local',
                        password_hash=generate_password_hash('Senha@123'),
                        role='provider')
        db.session.add(provider)
        db.session.commit()
    headers = case.auth('prestador@test.local')
    response = case.client.post('/api/provider/services', headers=headers,
                                json={'title': 'Corte',
                                      'category_id': case.category_id,
                                      'price': 50,
                                      'pricing_model': 'fixed'})
    assert response.status_code == 201, response.get_json()
    assert case.client.post('/api/provider/services', headers=headers,
                            json={'title': 'Y',
                                  'category_id': case.category_id,
                                  'price': 10,
                                  'pricing_model': 'invalido'}
                            ).status_code == 400


# 7. Liquidação ----------------------------------------------------------------

def _delivered_paid_order(case):
    _, oid = checkout(case, 'cash')
    with case.app.app_context():
        order = db.session.get(Order, oid)
        order.status = 'delivered'
        order.payment_status = 'paid'
        order.delivery.status = 'delivered'
        order.delivery.driver_id = case.driver_id
        fee = Transaction.query.filter_by(
            order_id=oid, type='delivery_fee').one()
        fee.beneficiary_id = case.driver_id
        db.session.commit()
    return oid


def test_settle_antes_da_entrega_e_sem_beneficiario_bloqueia(case):
    _, oid = checkout(case, 'cash')
    admin = case.auth('admin@test.local')
    with case.app.app_context():
        order = db.session.get(Order, oid)
        order.payment_status = 'paid'
        db.session.commit()
        fee_id = Transaction.query.filter_by(
            order_id=oid, type='delivery_fee').one().id
        store_id = Transaction.query.filter_by(
            order_id=oid, type='store_receivable').one().id
    rows = case.client.get('/api/admin/transactions', headers=admin).get_json()
    by_id = {row['id']: row for row in rows}
    assert by_id[fee_id]['can_settle'] is False
    assert case.client.patch(f'/api/admin/transactions/{fee_id}/settle',
                             headers=admin).status_code == 409
    assert case.client.patch(f'/api/admin/transactions/{store_id}/settle',
                             headers=admin).status_code == 409


def test_settle_cash_entregue_com_auditoria(case):
    case.app.config['ASAAS_ENABLED'] = True
    case.app.config['MANUAL_SETTLE_ALLOWED'] = False
    oid = _delivered_paid_order(case)
    admin = case.auth('admin@test.local')
    with case.app.app_context():
        store_tx = Transaction.query.filter_by(
            order_id=oid, type='store_receivable').one().id
    response = case.client.patch(
        f'/api/admin/transactions/{store_tx}/settle', headers=admin)
    assert response.status_code == 200, response.get_json()
    assert response.get_json()['status'] == 'settled'
    with case.app.app_context():
        assert AuditLog.query.filter_by(
            action='transaction.settle').count() == 1


def test_settle_nao_repete_repasse_via_split(case):
    oid = _delivered_paid_order(case)
    marker(case, oid, state='paid', split_wallet='wallet_test')
    admin = case.auth('admin@test.local')
    with case.app.app_context():
        store_tx = Transaction.query.filter_by(
            order_id=oid, type='store_receivable').one().id
    response = case.client.patch(
        f'/api/admin/transactions/{store_tx}/settle', headers=admin)
    assert response.status_code == 409
    assert 'split' in response.get_json()['error']


# 8. Refresh token --------------------------------------------------------------

def test_refresh_hash_familia_e_revogacoes(case):
    login = case.client.post('/api/auth/login', json={
        'email': 'cliente@test.local', 'password': 'Senha@123'}).get_json()
    original = login['refresh_token']
    with case.app.app_context():
        row = RefreshToken.query.one()
        assert row.token != original and len(row.token) == 64
        assert row.family_id
    rotated = case.client.post('/api/auth/refresh',
                               json={'refresh_token': original})
    assert rotated.status_code == 200
    new_token = rotated.get_json()['refresh_token']
    # Reuso derruba a família: o token novo também morre.
    assert case.client.post('/api/auth/refresh',
                            json={'refresh_token': original}
                            ).status_code == 401
    assert case.client.post('/api/auth/refresh',
                            json={'refresh_token': new_token}
                            ).status_code == 401


def test_troca_senha_e_desativacao_revogam_sessoes(case):
    login = case.client.post('/api/auth/login', json={
        'email': 'cliente@test.local', 'password': 'Senha@123'}).get_json()
    headers = {'Authorization': f"Bearer {login['access_token']}"}
    assert case.client.post('/api/auth/change-password', headers=headers,
                            json={'current_password': 'Senha@123',
                                  'new_password': 'NovaSenha@123'}
                            ).status_code == 200
    assert case.client.post('/api/auth/refresh',
                            json={'refresh_token': login['refresh_token']}
                            ).status_code == 401
    login2 = case.client.post('/api/auth/login', json={
        'email': 'cliente@test.local',
        'password': 'NovaSenha@123'}).get_json()
    admin = case.auth('admin@test.local')
    assert case.client.patch(f'/api/admin/users/{case.customer_id}',
                             headers=admin,
                             json={'active': False}).status_code == 200
    assert case.client.post('/api/auth/refresh',
                            json={'refresh_token': login2['refresh_token']}
                            ).status_code == 401
    # Reativar não ressuscita a sessão antiga.
    assert case.client.patch(f'/api/admin/users/{case.customer_id}',
                             headers=admin,
                             json={'active': True}).status_code == 200
    assert case.client.post('/api/auth/refresh',
                            json={'refresh_token': login2['refresh_token']}
                            ).status_code == 401
