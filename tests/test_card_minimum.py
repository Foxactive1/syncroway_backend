"""Valor mínimo de R$ 20,00 por pedido no cartão online (Asaas).

O cartão gera uma cobrança por pedido/loja; pedido abaixo do mínimo deve
ser barrado antes de qualquer chamada ao gateway, sem cobranças parciais
no carrinho multiloja e sem vazar JSON cru do Asaas ao cliente.
"""
from decimal import Decimal
from unittest.mock import patch

import pytest

import test_sprint2 as fixture_module
from app.extensions import db
from app.models import AsaasCustomer, AsaasPayment, Order
from app.payments import GatewayError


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


def card_order(c, headers, total):
    """Cria pedido via checkout e ajusta método/total para o cenário."""
    c.client.post('/api/cart/items', headers=headers,
                  json={'product_id': c.product_id, 'quantity': 1})
    result = c.client.post('/api/checkout', headers=headers, json={
        'address': 'Rua teste', 'payment_method': 'pix',
        'delivery_fees': {str(c.store_id): 0}, 'delivery_fee': 0})
    assert result.status_code == 201
    oid = result.get_json()['id']
    with c.app.app_context():
        order = db.session.get(Order, oid)
        order.payment_method = 'card_online'
        order.total_amount = Decimal(total)
        db.session.commit()
        code = order.code
    return oid, code


def test_single_order_below_minimum_blocked_without_gateway(case):
    headers = case.auth('cliente@test.local')
    oid, code = card_order(case, headers, '16.40')
    with patch('app.payments._api') as api:
        response = case.client.post(
            f'/api/payments/orders/{oid}', headers=headers, json={})
    assert response.status_code == 422
    body = response.get_json()
    assert body['code'] == 'card_minimum_not_met'
    assert body['minimum_amount'] == '20.00'
    assert body['orders'][0]['order_id'] == oid
    assert body['orders'][0]['amount'] == '16.40'
    assert body['orders'][0]['missing_amount'] == '3.60'
    assert 'R$ 20,00' in body['error'] and code in body['error']
    assert 'sandbox' not in body['error'] and '{' not in body['error']
    api.assert_not_called()
    with case.app.app_context():
        assert AsaasPayment.query.count() == 0


def test_multistore_batch_blocked_without_partial_charges(case):
    headers = case.auth('cliente@test.local')
    ok_id, _ = card_order(case, headers, '40.80')
    low_id, _ = card_order(case, headers, '16.40')
    # Frontend informa o lote na primeira cobrança: o backend barra o
    # conjunto inteiro antes de criar qualquer cobrança.
    with patch('app.payments._api') as api:
        response = case.client.post(
            f'/api/payments/orders/{ok_id}', headers=headers,
            json={'order_ids': [ok_id, low_id]})
    assert response.status_code == 422
    body = response.get_json()
    assert [o['order_id'] for o in body['orders']] == [low_id]
    api.assert_not_called()
    with case.app.app_context():
        assert AsaasPayment.query.count() == 0


def test_orders_at_or_above_minimum_follow_flow(case):
    headers = case.auth('cliente@test.local')
    oid, _ = card_order(case, headers, '20.00')
    with patch('app.payments._api', return_value={
            'id': 'pay_test',
            'invoiceUrl': 'https://sandbox.asaas.com/i/test'}) as api:
        response = case.client.post(
            f'/api/payments/orders/{oid}', headers=headers,
            json={'order_ids': [oid]})
    assert response.status_code == 201
    assert api.call_count == 1
    assert api.call_args.args[2]['billingType'] == 'CREDIT_CARD'
    assert api.call_args.args[2]['value'] == 20.0


def test_gateway_invalid_value_mapped_without_leak(case):
    headers = case.auth('cliente@test.local')
    oid, _ = card_order(case, headers, '29.90')
    detail = ('{"errors":[{"code":"invalid_value","description":'
              '"O valor mínimo para cobranças via Cartão de Crédito '
              'é R$ 20,00."}]}')
    error = GatewayError('Gateway retornou HTTP 400', status=400,
                         detail=detail)
    with patch('app.payments._api', side_effect=error):
        response = case.client.post(
            f'/api/payments/orders/{oid}', headers=headers, json={})
    assert response.status_code == 422
    body = response.get_json()
    assert body['code'] == 'card_minimum_not_met'
    assert 'R$ 20,00' in body['error']
    for leaked in ('sandbox', 'HTTP', 'invalid_value', '{', 'errors'):
        assert leaked not in body['error']
    with case.app.app_context():
        # Recusa definitiva libera nova tentativa (sem marcador preso).
        assert AsaasPayment.query.count() == 0
