# Integração de pagamentos Asaas — SyncroWay

## Formas de pagamento

Com `ASAAS_ENABLED=true`, o endpoint público `GET /api/public-config` anuncia PIX, boleto bancário e cartão online. Com o gateway desabilitado, permanecem somente dinheiro e cartão na entrega.

O checkout individual utiliza a forma escolhida no carrinho:
- `pix` → `billingType: PIX`
- `boleto` → `billingType: BOLETO`
- `card_online` → `billingType: CREDIT_CARD`

O checkout consolidado aceita PIX ou boleto. Todos os pedidos selecionados devem pertencer ao mesmo cliente, estar pendentes, usar a mesma forma de pagamento online e não possuir outra cobrança vinculada.

## Endpoints do cliente

| Operação | Endpoint |
|---|---|
| Criar cobrança individual | `POST /api/payments/orders/<order_id>` |
| Consultar cobrança individual | `GET /api/payments/orders/<order_id>` |
| QR Code PIX individual | `GET /api/payments/orders/<order_id>/pix` |
| Boleto individual | `GET /api/payments/orders/<order_id>/boleto` |
| Criar cobrança consolidada | `POST /api/payments/checkouts` |
| Consultar checkout | `GET /api/payments/checkouts/<checkout_id>` |
| QR Code PIX consolidado | `GET /api/payments/checkouts/<checkout_id>/pix` |
| Boleto consolidado | `GET /api/payments/checkouts/<checkout_id>/boleto` |

Para checkout consolidado, envie `order_ids`, `cpf_cnpj` e `billing_type` (`PIX` ou `BOLETO`).

## Dados retornados do boleto

A rota de boleto consulta a cobrança e o endpoint Asaas `GET /v3/payments/{id}/identificationField`. O payload SyncroWay contém:
- `bankSlipUrl`: URL do PDF;
- `identificationField`: linha digitável;
- `barCode`: código de barras;
- `nossoNumero`: identificador do boleto;
- `dueDate`: vencimento;
- `value`: valor da cobrança.

A linha digitável é consultada no Asaas sob demanda. Se o valor ou vencimento forem alterados, consulte novamente antes de exibir os dados atualizados.

## Webhook e conciliação

A confirmação continua dependente do webhook autenticado em `POST /api/webhooks/asaas`. Não considere uma cobrança criada como pagamento recebido. Eventos duplicados são tratados pela chave única do evento. Cobranças vencidas mantêm a reserva de estoque até a conciliação apropriada.

## Split e regras financeiras

A implementação mantém o split existente: 88% do subtotal de mercadorias para a carteira da loja e 12% para a plataforma. A taxa de entrega não integra o split da loja; é registrada separadamente para o motorista, sujeita à conclusão da entrega e às regras internas de liquidação. Tarifas do Asaas incidem sobre o valor líquido disponível e precisam ser consideradas na homologação.

## Homologação

Use `ASAAS_ENV=sandbox`, chave Sandbox e token de webhook separado da API key. O script `scripts/asaas_sandbox_smoke.py` cria cobranças descartáveis de R$ 1,00 para PIX e boleto, consulta os dados e tenta remover as cobranças pendentes ao final. O cliente de teste permanece no Sandbox.

Não use credenciais de Produção para smoke tests. A homologação de pagamento recebido exige simulação no painel Sandbox e entrega real do webhook a uma URL pública de staging.
