"""Triagem Bandit (B310): URL do gateway Asaas validada antes do urlopen.

A origem já era fixa no código; o teste trava a defesa em profundidade:
só https para os hosts oficiais, qualquer outra coisa falha fechado.
"""
import pytest

from app.payments import GatewayError, _validate_gateway_url


@pytest.mark.parametrize("url", [
    "https://api.asaas.com/v3/payments",
    "https://api-sandbox.asaas.com/v3/payments",
])
def test_aceita_hosts_oficiais_https(url):
    assert _validate_gateway_url(url) == url


@pytest.mark.parametrize("url", [
    "http://api.asaas.com/v3/payments",            # sem TLS
    "https://api.asaas.com.evil.example/v3",       # host parecido
    "https://evil.example/v3/payments",
    "file:///etc/passwd",
    "ftp://api.asaas.com/v3",
])
def test_recusa_esquema_ou_host_nao_permitido(url):
    with pytest.raises(GatewayError):
        _validate_gateway_url(url)
