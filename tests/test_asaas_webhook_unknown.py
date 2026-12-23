"""Webhook Asaas de cobrança desconhecida: informativo ignora, financeiro repete.

Regressão da penalização de 12/12/2026: o Asaas reenviou um
PAYMENT_CREATED antigo (externalReference sw-order-5, cobrança inexistente
na base atual) e o 503 gerou penalização da fila. Eventos sem efeito
financeiro devem responder 200 ignored; eventos que precisam conciliar
continuam 503 para o Asaas repetir.
"""
import pytest

import test_sprint2 as fixture_module
from app.extensions import db
from app.models import AsaasWebhookEvent


@pytest.fixture
def case():
    c = fixture_module.Sprint2TestCase(methodName="runTest")
    c.setUp()
    yield c
    c.tearDown()


def unknown_event(c, event_name, eid, date_created=None):
    body = {
            "id": eid,
            "event": event_name,
            "payment": {
                "id": "pay_desconhecido",
                "externalReference": "sw-order-5",
                "value": 207.5,
                "status": "PENDING",
            },
        }
    if date_created:
        body["dateCreated"] = date_created
    return c.client.post(
        "/api/webhooks/asaas",
        headers={"asaas-access-token": "test-webhook-token"},
        json=body,
    )


def test_unknown_payment_created_is_ignored(case):
    response = unknown_event(case, "PAYMENT_CREATED", "evt_created_unknown")
    assert response.status_code == 200
    assert response.get_json() == {"ok": True, "ignored": True}
    with case.app.app_context():
        record = db.session.get(AsaasWebhookEvent, "evt_created_unknown")
        assert record is not None
        assert record.processed_status == "ignored"
    # Reenvio do mesmo evento é duplicata, não novo processamento.
    again = unknown_event(case, "PAYMENT_CREATED", "evt_created_unknown")
    assert again.status_code == 200
    assert again.get_json()["duplicate"] is True


def test_unknown_payment_overdue_is_ignored(case):
    response = unknown_event(case, "PAYMENT_OVERDUE", "evt_overdue_unknown")
    assert response.status_code == 200
    assert response.get_json()["ignored"] is True


def test_unknown_payment_received_retries(case):
    response = unknown_event(case, "PAYMENT_RECEIVED", "evt_received_unknown")
    assert response.status_code == 503
    with case.app.app_context():
        # Rollback: evento não gravado, para o retry processar de verdade.
        assert db.session.get(AsaasWebhookEvent, "evt_received_unknown") is None


def test_unknown_payment_deleted_retries(case):
    response = unknown_event(case, "PAYMENT_DELETED", "evt_deleted_unknown")
    assert response.status_code == 503
    with case.app.app_context():
        assert db.session.get(AsaasWebhookEvent, "evt_deleted_unknown") is None


def test_old_unknown_payment_received_is_ignored(case):
    # PAYMENT_RECEIVED de 02/11/2026 reenviado semanas depois: cobrança
    # nunca existiu nesta base, retry só penaliza a fila.
    response = unknown_event(
        case, "PAYMENT_RECEIVED", "evt_received_old",
        date_created="2026-11-02 17:14:57",
    )
    assert response.status_code == 200
    assert response.get_json() == {"ok": True, "ignored": True}


def test_foreign_project_payment_received_is_ignored(case):
    # Conta Asaas compartilhada: cobrança do innova-ecommerce
    # (externalReference PED...) chega também neste webhook.
    # Nunca vai conciliar aqui: 200 ignored, sem penalizar a fila.
    response = case.client.post(
        "/api/webhooks/asaas",
        headers={"asaas-access-token": "test-webhook-token"},
        json={
            "id": "evt_foreign_received",
            "event": "PAYMENT_RECEIVED",
            "payment": {
                "id": "pay_outro_projeto",
                "externalReference": "PED20261223000000000",
                "value": 54.90,
                "status": "RECEIVED",
            },
        },
    )
    assert response.status_code == 200
    assert response.get_json() == {"ok": True, "ignored": True}
    with case.app.app_context():
        record = db.session.get(AsaasWebhookEvent, "evt_foreign_received")
        assert record is not None
        assert record.processed_status == "ignored"
