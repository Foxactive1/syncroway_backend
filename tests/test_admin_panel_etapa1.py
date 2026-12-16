"""Etapa 1 do painel admin: transações pagináveis/filtráveis e
detalhe do pedido (loja, cliente, itens, valores)."""
from decimal import Decimal

import pytest

import test_sprint2 as fixture_module
from app.extensions import db
from app.models import Order, Transaction


@pytest.fixture
def case():
    c = fixture_module.Sprint2TestCase(methodName='runTest')
    c.setUp()
    yield c
    c.tearDown()


def make_order(c):
    headers = c.auth('cliente@test.local')
    c.client.post('/api/cart/items', headers=headers,
                  json={'product_id': c.product_id, 'quantity': 2})
    result = c.client.post('/api/checkout', headers=headers, json={
        'address': 'Rua Cliente, 10', 'payment_method': 'cash',
        'delivery_fees': {str(c.store_id): 7}, 'delivery_fee': 7})
    assert result.status_code == 201, result.get_json()
    oid = result.get_json()['id']
    with c.app.app_context():
        order = db.session.get(Order, oid)
        order.payment_method = 'pix'
        order.payment_status = 'pending'
        db.session.commit()
    return oid


def test_admin_transactions_offset_order_filter_and_total(case):
    oid = make_order(case)
    admin = case.auth('admin@test.local')

    all_rows = case.client.get(
        '/api/admin/transactions?limit=500', headers=admin)
    assert all_rows.status_code == 200
    total = int(all_rows.headers['X-Total-Count'])
    assert total == len(all_rows.get_json()) >= 3

    page1 = case.client.get(
        '/api/admin/transactions?limit=2&offset=0', headers=admin)
    page2 = case.client.get(
        '/api/admin/transactions?limit=2&offset=2', headers=admin)
    ids1 = {r['id'] for r in page1.get_json()}
    ids2 = {r['id'] for r in page2.get_json()}
    assert len(ids1) == 2 and ids1.isdisjoint(ids2)
    assert int(page1.headers['X-Total-Count']) == total

    by_order = case.client.get(
        f'/api/admin/transactions?order_id={oid}', headers=admin)
    assert by_order.status_code == 200
    assert by_order.get_json()
    assert all(r['order_id'] == oid for r in by_order.get_json())
    # Pedido recém-criado via Pix ainda não pago: nada liquidável.
    assert all(r['can_settle'] is False for r in by_order.get_json())
    assert all(r['settle_blocked_reason'] for r in by_order.get_json())

    bad = case.client.get(
        '/api/admin/transactions?order_id=abc', headers=admin)
    assert bad.status_code == 400
    bad_offset = case.client.get(
        '/api/admin/transactions?offset=xyz', headers=admin)
    assert bad_offset.status_code == 400


def test_admin_order_detail_has_store_customer_items_and_totals(case):
    oid = make_order(case)
    admin = case.auth('admin@test.local')

    response = case.client.get(f'/api/admin/orders/{oid}', headers=admin)
    assert response.status_code == 200, response.get_json()
    body = response.get_json()
    assert body['id'] == oid
    assert body['store_name'] == 'Loja Teste'
    assert body['stores'] and body['stores'][0]['name'] == 'Loja Teste'
    assert body['customer']['email'] == 'cliente@test.local'
    assert body['payment_method'] == 'pix'
    assert body['payment_status'] == 'pending'
    assert body['address'] == 'Rua Cliente, 10'
    assert Decimal(body['subtotal']) > 0
    assert Decimal(body['delivery_fee']) == Decimal('7.00')
    assert 'discount_amount' in body and 'total' in body
    assert len(body['items']) == 1
    item = body['items'][0]
    assert item['quantity'] == 2
    assert item['store_name'] == 'Loja Teste'
    assert Decimal(item['total_price']) == (
        Decimal(item['unit_price']) * 2)

    missing = case.client.get('/api/admin/orders/999999', headers=admin)
    assert missing.status_code == 404

    customer = case.auth('cliente@test.local')
    forbidden = case.client.get(f'/api/admin/orders/{oid}', headers=customer)
    assert forbidden.status_code == 403
