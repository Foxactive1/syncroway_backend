# Lote 2 da auditoria — estorno, expiração, reemissão, revisão

## Estorno e chargeback

- `POST /api/admin/orders/<id>/refund` (admin): `{amount?, reason?,
  idempotency_key?}` ou header `Idempotency-Key`. Sem `amount` = saldo
  total restante. Valida contra `total - refunded_amount` sob lock do
  pedido e da cobrança; acima do saldo = 422 sem chamar o gateway.
- Gateway: `POST /payments/{id}/refund` no Asaas (individual ou
  consolidado — no consolidado o valor é a parte daquele pedido).
  Recusa 4xx = 422; timeout/5xx = 502 inconclusivo **sem gravar nada**
  (o webhook reconcilia). Cash/card_on_delivery: registro manual,
  motivo obrigatório, ator no `AuditLog`.
- Ledger: transação `refund` negativa (cliente) + reversão proporcional
  exata em centavos das transações originais — pendente reduz (zera →
  `refunded`), liquidada gera ajuste negativo `refund_adjustment`
  registrado sem tocar o lançamento original.
- Estorno parcial mantém `payment_status=paid` (saldo em
  `orders.refunded_amount`, cobrança `partially_refunded`) para não
  travar entrega/liquidação do restante. Total → `refunded`; se o
  pedido não foi entregue, cancela e devolve estoque/cupom 1x.
- Webhook `PAYMENT_REFUNDED`/`PARTIALLY_REFUNDED` reconcilia pelo
  acumulado `refundedValue` quando informado (delta, sem duplicar o
  estorno já registrado pelo endpoint); parcial sem valor informado vai
  para `partial_refund_review`. Chargeback
  (`PAYMENT_CHARGEBACK_REQUESTED`) tem estado próprio na cobrança e no
  pedido, reverte o ledger e não ressuscita com `RECEIVED` atrasado;
  disputa/aguardando reversão = `chargeback_review`.
  `PAYMENT_CREDIT_CARD_CAPTURE_REFUSED` marca a cobrança `refused`.

## Expiração (`expire-orders`)

Prazos configuráveis por env:

| Caso | Env | Default |
|---|---|---|
| Online sem cobrança emitida | `ORDER_PAYMENT_MINUTES` | 30 min |
| Cobrança emitida vencida (idade da cobrança) | `CHARGE_EXPIRY_HOURS` | 48 h |
| Cash pendente (produto, status pending) | `CASH_ORDER_EXPIRY_HOURS` | 24 h |

A cobrança Asaas vence em +1 dia e continua pagável vencida — por isso
48 h de idade antes de expirar/invalidar (DELETE pós-commit; pagamento
tardio cai em `paid_after_cancel_review`). Serviço agendado nunca
expira por este comando. Estoque e cupom voltam uma única vez.

Cron no Render: criar um **Cron Job** (serviço separado, mesmo repo)
com schedule `*/15 * * * *` e comando
`python -m flask --app run:app expire-orders`, com as mesmas envs do
web service (`DATABASE_URL` etc.). Não foi adicionado ao `render.yaml`
porque cron no Render é serviço pago à parte — decisão do dono. Sem
cron, rodar o comando manualmente; não há expiração oportunista.

## Reemissão

Cobrança morta (`overdue`/`cancelled`/`refused`) é substituída no
próprio retry: individual `POST /payments/orders/<id>` e consolidado
`POST /payments/checkouts` invalidam a cobrança vencida no Asaas
(GET + DELETE; se constar paga, 409) e criam outra, respeitando o
unique por pedido. Retry nunca devolve checkout morto. Estados
inconclusivos (`unknown`/`gateway_review`) não reemitem: vão para a
revisão abaixo.

## Estados de revisão

- `GET /api/admin/payments/review`: cobranças em `gateway_review`,
  `partial_refund_review`, `paid_after_cancel_review`, `unknown`,
  `cancel_review`, `chargeback(_review)`, com pedidos e saldos.
- `POST /api/admin/payments/review/<individual|consolidated>/<id>/resolve`
  com `{action, reason?}`:
  - `confirm_paid` exige `confirmed_amount` igual ao valor da cobrança;
  - `cancel` cancela pedidos não pagos devolvendo estoque/cupom
    (pago exige estorno);
  - `reissue` prova no gateway que a antiga não foi paga, invalida e
    libera nova cobrança (sem `external_id`, 409).
  Toda resolução grava `AuditLog` (`payment.review_resolve`).

## Cupom e cartão

- `applies_to` respeitado: cupom de serviços não desconta produto (e
  vice-versa) no `/coupons/validate` (subtotal elegível) e no checkout.
  Serviço agendado não tem fluxo de cupom — escopo garantido pela recusa.
- Rateio multi-loja exato em centavos (maior resto), soma igual ao
  desconto total, nenhuma loja negativa. Expiração devolve o cupom
  (mesma função do cancelamento).
- Mínimo de cartão R$ 20/pedido validado já no checkout (total por loja
  com desconto + frete), antes de criar pedido/reservar estoque, com a
  mesma mensagem pt-BR estruturada (`card_minimum_not_met`).
- Reconciliação individual coerente com webhook/consolidado: pedido
  cancelado pago vai para `paid_after_cancel_review`, não vira `paid`.

## Migration e ordem de deploy

Migration Alembic `c2d3e4f5a6b7` (aditiva): `refunded_amount` em
orders/asaas_payments/asaas_checkout_payments,
`transactions.reference_type/reference_key` (única) e novos estados nas
check constraints.

Ordem: backup → merge (lote 1 antes, se ainda não foi) → deploy com
`flask --app run:app db upgrade` no pre-deploy (conferir no painel se o
serviço foi criado manualmente) → health/commit → smoke: estorno
parcial sandbox, webhook de estorno, `expire-orders` manual, revisão
admin. Cron do Render é passo separado do dono.
