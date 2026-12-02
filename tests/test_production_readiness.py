from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
import pytest
from flask_migrate import upgrade
from sqlalchemy import inspect
import test_sprint2 as fixture_module
from app.models import Order, Product, AsaasPayment, AsaasRecipientWallet, AsaasCustomer, AsaasWebhookEvent, StockMovement, Transaction
from app.extensions import db
from app.utils import utcnow

@pytest.fixture
def case():
    c = fixture_module.Sprint2TestCase(methodName='runTest'); c.setUp()
    c.app.config['DELIVERY_FEE_FROM_CLIENT'] = False
    c.app.config['DELIVERY_FEE_PER_STORE'] = '7'
    yield c
    c.tearDown()

def checkout(c, online=False, payment_method=None):
    c.app.config['ASAAS_ENABLED'] = online
    headers = c.auth('cliente@test.local')
    c.client.post('/api/cart/items', headers=headers, json={'product_id': c.product_id, 'quantity': 1})
    method = payment_method or ('pix' if online else 'cash')
    result = c.client.post('/api/checkout', headers=headers, json={'address': 'Rua teste', 'payment_method': method, 'delivery_fees': {str(c.store_id): 0}, 'delivery_fee': 0})
    assert result.status_code == 201
    return headers, result.get_json()['id']

def marker(c, oid, state='pending'):
    with c.app.app_context():
        db.session.add(AsaasPayment(order_id=oid, external_id='pay_test', state=state, billing_type='PIX', amount=107, split_wallet_id='wallet_test', split_percent=90))
        db.session.commit()

def event(c, event_name, eid='evt_1'):
    return c.client.post('/api/webhooks/asaas', headers={'asaas-access-token': 'test-webhook-token'}, json={'id': eid, 'event': event_name, 'payment': {'id': 'pay_test'}})

def test_freight_is_server_owned_and_online_is_disabled(case):
    headers, oid = checkout(case)
    with case.app.app_context():
        assert db.session.get(Order, oid).delivery_fee == Decimal('7')
    response = case.client.post('/api/checkout', headers=headers, json={'address': 'Rua', 'payment_method':'pix'})
    assert response.status_code == 409

def test_cancel_restores_stock_once(case):
    headers, oid = checkout(case)
    for _ in range(2): assert case.client.post(f'/api/orders/{oid}/cancel', headers=headers).status_code == 200
    with case.app.app_context():
        assert db.session.get(Product, case.product_id).stock == 10
        assert StockMovement.query.filter_by(type='return_in').count() == 1

def test_expiry_never_releases_stock_with_remote_charge(case):
    _, oid = checkout(case, True)
    with case.app.app_context():
        db.session.get(Order, oid).payment_release_at = utcnow() - timedelta(minutes=1)
        db.session.commit()
    marker(case, oid)
    assert case.app.test_cli_runner().invoke(args=['expire-orders']).exit_code == 0
    with case.app.app_context(): assert db.session.get(Product, case.product_id).stock == 9

def test_expiry_releases_unbilled_online_reservation(case):
    _, oid = checkout(case, True)
    with case.app.app_context():
        db.session.get(Order, oid).payment_release_at = utcnow() - timedelta(minutes=1)
        db.session.commit()
    result = case.app.test_cli_runner().invoke(args=['expire-orders'])
    assert result.exit_code == 0, result.output
    with case.app.app_context(): assert db.session.get(Product, case.product_id).stock == 10

def test_overdue_keeps_stock_deleted_restores_it(case):
    _, oid = checkout(case, True); marker(case, oid)
    assert event(case, 'PAYMENT_OVERDUE').status_code == 200
    with case.app.app_context(): assert db.session.get(Product, case.product_id).stock == 9
    assert event(case, 'PAYMENT_DELETED', 'evt_2').status_code == 200
    assert event(case, 'PAYMENT_DELETED', 'evt_2').get_json()['duplicate'] is True
    with case.app.app_context(): assert db.session.get(Product, case.product_id).stock == 10
    assert event(case, 'PAYMENT_RECEIVED', 'evt_3').status_code == 200
    with case.app.app_context():
        assert db.session.get(Order, oid).status == 'cancelled'
        assert AsaasPayment.query.one().state == 'paid_after_cancel_review'

def test_unmatched_syncroway_webhook_retries(case):
    response = case.client.post('/api/webhooks/asaas', headers={'asaas-access-token':'test-webhook-token'}, json={'id':'evt_race','event':'PAYMENT_RECEIVED','payment':{'id':'pay_unknown','externalReference':'sw-order-1'}})
    assert response.status_code == 503
    with case.app.app_context(): assert db.session.get(AsaasWebhookEvent, 'evt_race') is None

def test_payment_creation_and_timeout_are_durable(case):
    headers, oid = checkout(case, True)
    with case.app.app_context():
        db.session.add(AsaasRecipientWallet(store_id=case.store_id, wallet_id='wallet_test', enabled=True))
        db.session.add(AsaasCustomer(user_id=case.customer_id, external_id='cus_test'))
        db.session.commit()
    from app.payments import GatewayError
    with patch('app.payments._api', side_effect=GatewayError('timeout')):
        assert case.client.post(f'/api/payments/orders/{oid}', headers=headers, json={}).status_code == 502
    assert case.client.post(f'/api/payments/orders/{oid}', headers=headers, json={}).status_code == 409
    with case.app.app_context(): assert AsaasPayment.query.one().state == 'unknown'

def test_payment_creation_pix_and_paid_webhook(case):
    headers, oid = checkout(case, True)
    with case.app.app_context():
        db.session.add(AsaasRecipientWallet(store_id=case.store_id, wallet_id='wallet_test', enabled=True))
        db.session.add(AsaasCustomer(user_id=case.customer_id, external_id='cus_test'))
        db.session.commit()
    with patch('app.payments._api', return_value={'id':'pay_test','invoiceUrl':'https://sandbox.asaas.com/i/test'}) as api:
        assert case.client.post(f'/api/payments/orders/{oid}', headers=headers, json={}).status_code == 201
        assert case.client.post(f'/api/payments/orders/{oid}', headers=headers, json={}).status_code == 200
        assert api.call_count == 1
    assert event(case,'PAYMENT_RECEIVED').status_code == 200
    assert case.client.get(f'/api/payments/orders/{oid}', headers=headers).get_json()['order_payment_status'] == 'paid'

def test_offline_payment_requires_evidence_and_audit(case):
    _, oid = checkout(case)
    admin = case.auth('admin@test.local')
    endpoint = f'/api/admin/orders/{oid}/confirm-offline-payment'
    assert case.client.post(endpoint, headers=admin, json={}).status_code == 400
    assert case.client.post(endpoint, headers=admin, json={'reference':'receipt-123'}).status_code == 200
    with case.app.app_context():
        from app.models import AuditLog
        assert AuditLog.query.filter_by(action='offline_payment').count() == 1

def test_migrations_install_and_match_models(tmp_path):
    from app import create_app
    from app.config import Config
    class C(Config):
        SQLALCHEMY_DATABASE_URI = f'sqlite:///{tmp_path / "migration.db"}'
        RATELIMIT_ENABLED = False
    app = create_app(C)
    with app.app_context():
        upgrade(directory=str(Path(__file__).resolve().parents[1] / 'migrations'))
        from alembic.migration import MigrationContext
        from alembic.autogenerate import compare_metadata
        with db.engine.connect() as conn:
            assert compare_metadata(MigrationContext.configure(conn), db.metadata) == []
        db.session.remove(); db.engine.dispose()

def test_paid_order_cannot_cancel_or_release_stock(case):
    headers, oid = checkout(case, True); marker(case, oid)
    assert event(case, 'PAYMENT_RECEIVED').status_code == 200
    assert case.client.post(f'/api/orders/{oid}/cancel', headers=headers).status_code == 409
    with case.app.app_context(): assert db.session.get(Product, case.product_id).stock == 9

def test_reconcile_rejects_wrong_order_reference(case):
    _, oid = checkout(case, True); marker(case, oid, 'unknown')
    admin = case.auth('admin@test.local')
    with patch('app.payments._api', return_value={'externalReference':'sw-order-other','value':107,'status':'RECEIVED'}):
        assert case.client.post(f'/api/admin/payments/orders/{oid}/reconcile', headers=admin, json={}).status_code == 409
    with case.app.app_context(): assert db.session.get(Order, oid).payment_status == 'pending'

def test_invalid_json_and_login_rate_limit(case):
    assert case.client.post('/api/auth/login', json=['bad']).status_code == 400
    from app import create_app
    from app.config import Config
    class LimitedConfig(Config):
        SQLALCHEMY_DATABASE_URI = case.app.config['SQLALCHEMY_DATABASE_URI']
        RATELIMIT_ENABLED = True
        TESTING = True
    limited = create_app(LimitedConfig).test_client()
    statuses = [limited.post('/api/auth/login', json={'email':'invalid@example.com','password':'wrong'}).status_code for _ in range(11)]
    assert statuses[-1] == 429


def test_fixed_store_payout_is_88_percent_of_merchandise_only():
    from app.payments import _fixed_store_payout
    assert _fixed_store_payout(Decimal("200.00")) == Decimal("176.00")
    assert _fixed_store_payout(Decimal("19.99")) == Decimal("17.59")
    assert _fixed_store_payout(Decimal("0.01")) == Decimal("0.01")


def test_checkout_models_are_registered():
    from app.models import AsaasCheckoutPayment, AsaasCheckoutOrder
    assert AsaasCheckoutPayment.__tablename__ == "asaas_checkout_payments"
    assert AsaasCheckoutOrder.__tablename__ == "asaas_checkout_orders"


def test_consolidated_checkout_creates_one_pix_and_updates_all_orders(case):
    headers, oid = checkout(case, True)
    with case.app.app_context():
        db.session.add(AsaasRecipientWallet(
            store_id=case.store_id, wallet_id="wallet_consolidated", enabled=True
        ))
        db.session.add(AsaasCustomer(
            user_id=case.customer_id, external_id="cus_consolidated"
        ))
        db.session.commit()
    from app.models import AsaasCheckoutPayment, AsaasCheckoutOrder
    from app.payments import _api
    with patch("app.payments._api", return_value={
        "id": "pay_checkout_test", "invoiceUrl": "https://sandbox.asaas.com/i/checkout"
    }) as api:
        response = case.client.post(
            "/api/payments/checkouts", headers=headers, json={"order_ids": [oid]}
        )
        assert response.status_code == 201, response.get_json()
        body = response.get_json()
        assert body["amount"] == "107.00"
        assert body["allocation"]["stores_total"] == "88.00"
        assert api.call_count == 1
        payload = api.call_args.args[2]
        assert payload["externalReference"] == f"sw-checkout-{body['id']}"
        assert payload["split"] == [{"walletId": "wallet_consolidated", "fixedValue": 88.0}]
        again = case.client.post(
            "/api/payments/checkouts", headers=headers, json={"order_ids": [oid]}
        )
        assert again.status_code == 200
    with case.app.app_context():
        checkout_row = AsaasCheckoutPayment.query.one()
        assert checkout_row.state == "pending"
        assert AsaasCheckoutOrder.query.one().store_payout == Decimal("88.00")
        ledger = {
            tx.type: tx.amount for tx in Transaction.query.filter_by(order_id=oid).all()
        }
        assert ledger["commission"] == Decimal("12.00")
        assert ledger["store_receivable"] == Decimal("88.00")
        assert ledger["delivery_fee"] == Decimal("7.00")
    webhook = case.client.post(
        "/api/webhooks/asaas",
        headers={"asaas-access-token": "test-webhook-token"},
        json={"id": "evt_checkout_paid", "event": "PAYMENT_RECEIVED",
              "payment": {"id": "pay_checkout_test",
                          "externalReference": f"sw-checkout-{body['id']}"}},
    )
    assert webhook.status_code == 200
    with case.app.app_context():
        assert db.session.get(Order, oid).payment_status == "paid"


def test_boleto_payment_creation_and_details(case):
    headers, oid = checkout(case, True, "boleto")
    with case.app.app_context():
        db.session.add(AsaasRecipientWallet(
            store_id=case.store_id, wallet_id="wallet_boleto", enabled=True
        ))
        db.session.add(AsaasCustomer(
            user_id=case.customer_id, external_id="cus_boleto"
        ))
        db.session.commit()
    from app.payments import _api
    with patch("app.payments._api", side_effect=[
        {"id": "pay_boleto_test", "bankSlipUrl": "https://sandbox.asaas.com/b/test"}
    ]) as api:
        created = case.client.post(
            f"/api/payments/orders/{oid}", headers=headers, json={}
        )
        assert created.status_code == 201
        assert created.get_json()["billing_type"] == "BOLETO"
        assert api.call_args.args[2]["billingType"] == "BOLETO"
    with patch("app.payments._api", side_effect=[
        {"bankSlipUrl": "https://sandbox.asaas.com/b/test", "dueDate": "2026-12-15", "value": 107},
        {"identificationField": "00190.00009 01234.567890 12345.678901 1 99990000010700",
         "barCode": "00199999000001070000000000000000000000000000",
         "nossoNumero": "123456789"},
    ]):
        response = case.client.get(
            f"/api/payments/orders/{oid}/boleto", headers=headers
        )
        assert response.status_code == 200
        assert response.get_json()["bankSlipUrl"].endswith("/b/test")
        assert response.get_json()["identificationField"].startswith("00190")
        assert response.get_json()["dueDate"] == "2026-12-15"


def test_consolidated_boleto_creates_one_charge_and_returns_slip_data(case):
    headers, oid = checkout(case, True, "boleto")
    with case.app.app_context():
        db.session.add(AsaasRecipientWallet(
            store_id=case.store_id, wallet_id="wallet_boleto_checkout", enabled=True
        ))
        db.session.add(AsaasCustomer(
            user_id=case.customer_id, external_id="cus_boleto_checkout"
        ))
        db.session.commit()
    from app.models import AsaasCheckoutPayment
    with patch("app.payments._api", side_effect=[
        {"id": "pay_boleto_checkout", "bankSlipUrl": "https://sandbox.asaas.com/b/checkout"}
    ]) as api:
        response = case.client.post(
            "/api/payments/checkouts", headers=headers,
            json={"order_ids": [oid], "billing_type": "BOLETO"},
        )
        assert response.status_code == 201, response.get_json()
        body = response.get_json()
        assert body["billing_type"] == "BOLETO"
        assert api.call_args.args[2]["billingType"] == "BOLETO"
    with case.app.app_context():
        row = AsaasCheckoutPayment.query.one()
        assert row.billing_type == "BOLETO"
    with patch("app.payments._api", side_effect=[
        {"bankSlipUrl": "https://sandbox.asaas.com/b/checkout", "dueDate": "2026-12-15", "value": 107},
        {"identificationField": "00190.00009 01234.567890 12345.678901 1 99990000010700",
         "barCode": "00199999000001070000000000000000000000000000",
         "nossoNumero": "123456789"},
    ]):
        slip = case.client.get(
            f"/api/payments/checkouts/{body['id']}/boleto", headers=headers
        )
        assert slip.status_code == 200
        assert slip.get_json()["identificationField"].startswith("00190")


def test_public_config_exposes_boleto_only_when_asaas_enabled(case):
    case.app.config["ASAAS_ENABLED"] = False
    disabled = case.client.get("/api/public-config").get_json()
    assert "boleto" not in disabled["payment_methods"]
    case.app.config["ASAAS_ENABLED"] = True
    enabled = case.client.get("/api/public-config").get_json()
    assert {"pix", "boleto", "card_online"}.issubset(set(enabled["payment_methods"]))
