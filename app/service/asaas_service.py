import os
import requests

class AsaasService:
    def __init__(self):
        self.base_url = os.getenv("ASAAS_API_URL", "https://sandbox.asaas.com/api/v3").rstrip("/")
        self.api_key = os.getenv("ASAAS_API_KEY", "")
        self.headers = {
            "accept": "application/json",
            "content-type": "application/json",
            "access_token": self.api_key,
        }

    def get_or_create_customer(self, name: str, cpf_cnpj: str, email: str = None, phone: str = None) -> str:
        clean_doc = "".join(filter(str.isdigit, cpf_cnpj or ""))
        resp = requests.get(
            f"{self.base_url}/customers",
            headers=self.headers,
            params={"cpfCnpj": clean_doc},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json().get("data", [])
        if data:
            return data[0]["id"]

        payload = {
            "name": name,
            "cpfCnpj": clean_doc,
            "email": email,
            "mobilePhone": "".join(filter(str.isdigit, phone or "")),
            "notificationDisabled": True,
        }
        create_resp = requests.post(
            f"{self.base_url}/customers",
            headers=self.headers,
            json=payload,
            timeout=15,
        )
        create_resp.raise_for_status()
        return create_resp.json()["id"]

    def create_pix_payment(self, customer_id: str, value: float, external_reference: str, description: str) -> dict:
        from datetime import date
        payload = {
            "customer": customer_id,
            "billingType": "PIX",
            "value": round(float(value), 2),
            "dueDate": date.today().isoformat(),
            "description": description,
            "externalReference": str(external_reference),
        }
        resp = requests.post(
            f"{self.base_url}/payments",
            headers=self.headers,
            json=payload,
            timeout=15,
        )
        resp.raise_for_status()
        payment = resp.json()
        payment_id = payment["id"]

        # Busca o QR Code Base64 e o Copia e Cola imediatamente
        qr_resp = requests.get(
            f"{self.base_url}/payments/{payment_id}/pixQrCode",
            headers=self.headers,
            timeout=15,
        )
        qr_resp.raise_for_status()
        qr_data = qr_resp.json()

        return {
            "payment_id": payment_id,
            "status": payment.get("status", "PENDING"),
            "invoice_url": payment.get("invoiceUrl"),
            "encoded_image": qr_data.get("encodedImage"),
            "payload": qr_data.get("payload"),
            "expiration_date": qr_data.get("expirationDate"),
        }
