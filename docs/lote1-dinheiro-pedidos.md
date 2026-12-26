# Lote 1 da auditoria — dinheiro/pedidos

Correções dos críticos 1, 2, 4–9 da auditoria de 2026-12-26 (estorno/
chargeback completo e expiração/reemissão são o lote 2).

## O que mudou

1. **Dupla cobrança entre fluxos**: cobrança individual recusa (409) pedido
   com vínculo consolidado vivo; o consolidado já recusava o inverso.
2. **Cancelamento unificado** (`app/operations.py:cancel_order_central`):
   cliente/loja/admin/webhook/expiração usam a mesma função. Pago não
   cancela sem estorno (409); cobrança viva é marcada cancelada e invalidada
   no Asaas (DELETE best-effort pós-commit; se sobreviver e for paga, o
   webhook cai em `paid_after_cancel_review`); estoque e cupom voltam uma
   única vez (flags `stock_returned`/`coupon_returned`); enviado/entregue
   não cancela. Pedido em checkout consolidado com irmãos vivos não cancela
   sozinho (409) — cancelar o checkout inteiro pelo suporte.
3. **Webhook com lock e máquina de estados**: OVERDUE/DELETED após pago não
   regridem; REFUNDED em pedido pendente cancela e libera estoque/cupom;
   RECEIVED não apaga `partial_refund_review`; valor não-numérico e
   PAYMENT_DELETED com entrega iniciada respondem 200 (revisão), sem
   penalizar a fila.
4. **Serviço**: concluir agendamento conclui o pedido (`scheduled→completed`),
   marca pago, gera ledger uma vez e incrementa `completed_jobs` só na
   conclusão real. Erros propagam (409), sem `except: pass`.
5. **Motorista/cash**: assign/accept exigem pedido entregável
   (pending/confirmed/preparing/ready; gateway exige pago); coleta exige
   `ready`; entrega cash não paga exige `cash_received: true` no
   `PATCH /driver/deliveries/<id>` — registra `cash_received_at/by`, marca o
   pedido pago e audita (`cash.received`). Sem confirmação: 409
   `cash_confirmation_required`. Dashboard/histórico só contam entrega de
   pedido pago.
6. **Rotas 500**: `UserRole.ALL` e `ServicePricingModel.ALL` criados —
   POST /admin/users, PATCH role e POST /provider/services voltam a
   funcionar com validação.
7. **Liquidação**: regra única (`_settle_block_reason`) para `can_settle` e
   endpoint — só após entrega/conclusão, com beneficiário identificado
   (platform é exceção), escrow respeitado, repasse via split não liquida
   de novo (individual por `split_wallet_id`, consolidado por
   `split_enabled`), gate `MANUAL_SETTLE_ALLOWED` só para pedido de gateway
   (cash liquida manualmente). Liquidação grava `AuditLog`
   (`transaction.settle`, quem/quando/valor). Settle repetido é idempotente.
8. **Refresh token**: banco guarda só SHA-256; família por sessão — reuso de
   token rotacionado derruba a família; troca de senha
   (`POST /auth/change-password` com `current_password`/`new_password`, e
   reset pelo admin) e desativação revogam todas as sessões; reativar não
   ressuscita. **Tokens emitidos antes deste lote param de valer (apagados
   na migration): todos relogam uma vez.**

## Contrato para o frontend

- Entrega cash: enviar `{"status": "delivered", "cash_received": true}`.
- Coleta só com pedido `ready` (loja precisa confirmar → ready antes).
- Troca de senha: `POST /auth/change-password`; depois, login de novo.

## Migration e ordem de deploy

Migration Alembic `b1c2d3e4f5a6` (aditiva): `orders.stock_returned`,
`orders.coupon_returned`, `deliveries.cash_received_at/by`,
`refresh_tokens.family_id`, `asaas_checkout_payments.split_enabled`;
backfill de pedidos cancelados e limpeza dos refresh tokens antigos.

Ordem: backup → merge → deploy com `flask --app run:app db upgrade`
(o `render.yaml` já tem isso no `preDeployCommand`; se o serviço foi criado
manualmente no Render, conferir se o pre-deploy roda — senão rodar a
migration antes de subir o código novo, pois ele seleciona as colunas
novas) → conferir health/commit → smoke: login (relogin esperado),
cancelamento com cobrança, entrega cash com confirmação.
