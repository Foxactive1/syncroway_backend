"""Disposable PIX smoke test against Asaas Sandbox only."""
from __future__ import annotations

import json
import os
import sys
import uuid
from datetime import date, timedelta
from decimal import Decimal
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

BASE_URL = "https://api-sandbox.asaas.com/v3"  # Intentionally not configurable.
API_KEY = os.environ.get("ASAAS_SANDBOX_API_KEY", "").strip()
CPF_CNPJ = "".join(c for c in os.environ.get("ASAAS_TEST_CPF_CNPJ", "") if c.isdigit())
EMAIL = os.environ.get("ASAAS_TEST_EMAIL", "").strip()
AMOUNT = Decimal("1.00")


class SandboxError(RuntimeError):
    pass


def api(method: str, path: str, payload: dict | None = None) -> dict:
    if not API_KEY:
        raise SandboxError("Secret ASAAS_SANDBOX_API_KEY não configurado.")
    body = json.dumps(payload).encode() if payload is not None else None
    req = Request(
        BASE_URL + path, data=body, method=method,
        headers={
            "access_token": API_KEY,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "SyncroWay-Sandbox-CI/1.0",
        },
    )
    try:
        with urlopen(req, timeout=25) as response:
            raw = response.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except HTTPError as exc:
        # Do not echo provider response bodies: they may contain customer data.
        raise SandboxError(f"Asaas Sandbox retornou HTTP {exc.code}. Consulte os detalhes no painel sem expor documentos ou tokens nos logs.") from exc
    except (URLError, TimeoutError) as exc:
        raise SandboxError(f"Falha de comunicação com Asaas Sandbox: {exc}") from exc


def main() -> int:
    if len(CPF_CNPJ) not in (11, 14):
        raise SandboxError("ASAAS_TEST_CPF_CNPJ deve conter documento fictício de teste (11 ou 14 dígitos).")
    if not EMAIL or "@" not in EMAIL:
        raise SandboxError("ASAAS_TEST_EMAIL deve ser um e-mail de teste válido.")

    run_id = uuid.uuid4().hex[:12]
    payment_id = None
    cleanup_error = None
    print("Asaas Sandbox: smoke test iniciado; valor fixo R$ 1,00.")

    customer = api("POST", "/customers", {
        "name": "SyncroWay CI Sandbox",
        "email": EMAIL,
        "cpfCnpj": CPF_CNPJ,
        "externalReference": f"syncroway-ci-customer-{run_id}",
        "notificationDisabled": True,
    })
    customer_id = customer.get("id")
    if not customer_id:
        raise SandboxError("Asaas não retornou ID do cliente.")
    print(f"PASS customers: cliente criado ({customer_id}).")

    try:
        payment = api("POST", "/payments", {
            "customer": customer_id,
            "billingType": "PIX",
            "value": float(AMOUNT),
            "dueDate": (date.today() + timedelta(days=1)).isoformat(),
            "description": "SyncroWay CI - cobrança descartável Sandbox",
            "externalReference": f"syncroway-ci-payment-{run_id}",
        })
        payment_id = payment.get("id")
        if not payment_id:
            raise SandboxError("Asaas não retornou ID da cobrança.")
        if payment.get("billingType") != "PIX":
            raise SandboxError("Cobrança criada com billingType diferente de PIX.")
        if Decimal(str(payment.get("value", "0"))) != AMOUNT:
            raise SandboxError("Valor retornado diverge de R$ 1,00.")
        print(f"PASS payments: cobrança PIX criada ({payment_id}).")

        qr = api("GET", f"/payments/{payment_id}/pixQrCode")
        if not qr.get("payload") or not qr.get("encodedImage"):
            raise SandboxError("QR Code Pix não retornou payload e encodedImage.")
        print("PASS pixQrCode: payload e imagem disponíveis.")

        current = api("GET", f"/payments/{payment_id}")
        if current.get("id") != payment_id or current.get("billingType") != "PIX":
            raise SandboxError("Consulta da cobrança não corresponde ao pagamento criado.")
        print(f"PASS payment lookup: status {current.get('status', 'indisponível')}.")
    finally:
        if payment_id:
            try:
                api("DELETE", f"/payments/{payment_id}")
                print("PASS cleanup: remoção da cobrança de Sandbox solicitada.")
            except SandboxError as exc:
                cleanup_error = str(exc)
                print("WARN cleanup: verifique manualmente a cobrança no painel Sandbox.")

    if cleanup_error:
        raise SandboxError("Falha ao remover cobrança de teste: " + cleanup_error)
    print("RESULT: Asaas Sandbox PIX smoke test aprovado.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SandboxError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        raise SystemExit(1)
