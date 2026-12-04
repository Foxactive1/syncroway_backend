"""Fachada de compatibilidade para a integração Asaas.

O transporte HTTP, a URL, a autenticação e o tratamento de erros são
centralizados em :mod:`app.payments`. Este módulo mantém a API legada
AsaasService sem criar um segundo cliente HTTP independente.

As rotas e os fluxos oficiais de pagamento devem continuar usando
`app.payments` diretamente.
"""
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from urllib.parse import urlencode


def _api():
    # Import tardio evita dependência circular durante a inicialização Flask.
    from ..payments import _api as payments_api
    return payments_api


def _digits(value):
    return "".join(char for char in str(value or "") if char.isdigit())


def _money(value):
    try:
        amount = Decimal(str(value)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
    except Exception as exc:
        raise ValueError("Valor de pagamento inválido") from exc
    if not amount.is_finite() or amount <= 0:
        raise ValueError("Valor de pagamento deve ser maior que zero")
    return amount


class AsaasService:
    """Adaptador legado que delega todo HTTP ao módulo payments."""

    def get_or_create_customer(
        self,
        name: str,
        cpf_cnpj: str,
        email: str = None,
        phone: str = None,
    ) -> str:
        document = _digits(cpf_cnpj)
        if len(document) not in (11, 14):
            raise ValueError("Informe CPF/CNPJ válido do pagador")

        query = urlencode({"cpfCnpj": document})
        response = _api()("GET", f"/customers?{query}")
        customers = response.get("data") or []
        if customers:
            customer_id = customers[0].get("id")
            if customer_id:
                return customer_id

        payload = {
            "name": name,
            "cpfCnpj": document,
            "notificationDisabled": True,
        }
        if email:
            payload["email"] = email
        clean_phone = _digits(phone)
        if clean_phone:
            payload["mobilePhone"] = clean_phone

        created = _api()("POST", "/customers", payload)
        customer_id = created.get("id")
        if not customer_id:
            from ..payments import GatewayError
            raise GatewayError("Asaas não retornou o identificador do cliente")
        return customer_id

    def create_pix_payment(
        self,
        customer_id: str,
        value,
        external_reference: str,
        description: str,
    ) -> dict:
        if not customer_id:
            raise ValueError("customer_id é obrigatório")

        amount = _money(value)
        payment = _api()("POST", "/payments", {
            "customer": customer_id,
            "billingType": "PIX",
            "value": float(amount),
            "dueDate": date.today().isoformat(),
            "description": description,
            "externalReference": str(external_reference),
        })
        payment_id = payment.get("id")
        if not payment_id:
            from ..payments import GatewayError
            raise GatewayError("Asaas não retornou o identificador da cobrança")

        qr_data = _api()("GET", f"/payments/{payment_id}/pixQrCode")
        return {
            "payment_id": payment_id,
            "status": payment.get("status", "PENDING"),
            "invoice_url": payment.get("invoiceUrl"),
            "encoded_image": qr_data.get("encodedImage"),
            "payload": qr_data.get("payload"),
            "expiration_date": qr_data.get("expirationDate"),
        }
