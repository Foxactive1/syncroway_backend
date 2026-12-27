# Troca de método de pagamento pelo cliente

## Contrato

`POST /api/orders/<order_id>/payment-method` — autenticado, somente o
dono do pedido (papel `customer`; loja/admin recebem 403).

```json
{"payment_method": "pix" | "card_online" | "cash"}
```

Sucesso `200` (grupo inteiro do checkout, serializado como em
`GET /api/orders`):

```json
{"payment_method": "pix", "orders": [{"id": 1, "code": "SW-…",
  "status": "pending", "payment_status": "pending",
  "payment_method": "pix", "total": "107.00", "…": "…"}]}
```

Erros:

| HTTP | `error`/`code` | Quando |
|---|---|---|
| 400 | `invalid_payment_method` | método fora de pix/card_online/cash |
| 404 | `order_not_found` | pedido inexistente **ou de outro cliente** (não vaza) |
| 409 | `already_paid` | algum pedido do grupo já pago |
| 409 | `order_cancelled` | algum pedido do grupo cancelado |
| 409 | `order_not_exchangeable` | status não pendente (confirmado, entregue, serviço…) |
| 409 | `charge_already_paid` | cobrança atual consta paga (local ou gateway) |
| 409 | `charge_state_review` | cobrança inconclusiva/em revisão (creating, unknown…) |
| 409 | `card_minimum_not_met` | cartão com pedido < R$ 20,00 |

Todo 409 traz `{"error": <code>, "code": <code>, "message": <pt-BR>}`.
O `card_minimum_not_met` traz ainda `minimum_amount` e `orders[]` com
`order_id`, `code`, `store_id`, `store_name`, `amount` e
`missing_amount` por pedido abaixo do mínimo (mesmo formato do
checkout; base = subtotal com desconto + frete = `total_amount`).

Depois da troca o frontend gera a cobrança do novo método pelos fluxos
existentes, sem duplicar: Pix → `POST /api/payments/checkouts` com
**todos** os `order_ids` do grupo retornado; cartão →
`POST /api/payments/orders/<id>` por pedido (com `order_ids` do grupo
para validar o lote); cash → nenhuma cobrança.

## Regras

- Só pedido `pending` + `payment_status=pending` (produto) troca, e o
  grupo inteiro do checkout troca atomicamente sob lock (pedidos →
  cobranças, ordem de id). Se um pedido do grupo não pode trocar,
  nenhum troca; nunca grupo misto.
- Grupo = `orders.checkout_ref` (gravado no checkout). Pedido legado
  sem ref: grupo inferido pelo vínculo da cobrança consolidada e/ou
  pelo `checkout_ref` do cupom; sem nenhum dos dois, o próprio pedido
  (limitação: multi-loja legado sem cupom e sem cobrança consolidada
  não tem grupo identificável no banco).
- Mesmo método no grupo inteiro = 200 idempotente, sem invalidar a
  cobrança viva e sem auditoria.
- Cobrança viva (`pending`/`overdue`, individual ou consolidada) é
  verificada no Asaas antes de qualquer efeito: constando paga → 409
  sem trocar e o estado local é sincronizado como pago. Senão é
  invalidada best-effort (`DELETE`) e marcada `cancelled` antes da
  troca; falha de verificação/remoção não impede a troca.
- Cobrança antiga paga depois (webhook ou refresh) **não** marca o
  pedido pago: cai em `paid_after_cancel_review` (revisão do admin,
  estorno manual). O eco `PAYMENT_DELETED` da invalidação e um
  eventual `PAYMENT_REFUNDED` da cobrança antiga também não cancelam
  o pedido, que segue vivo no método novo.
- Linhas de cobrança mortas (`cancelled`/`refused`/
  `paid_after_cancel_review`) não bloqueiam a cobrança do novo método:
  o consolidado as ignora e a individual as substitui (com trilha na
  auditoria quando havia dinheiro em revisão).
- Auditoria: `AuditLog` `order.payment_method_changed` por pedido do
  grupo, com ator, métodos anteriores por pedido, método novo,
  `order_ids` e cobranças invalidadas.
- A expiração de reserva (`expire-orders`) conta o prazo da última
  troca (`payment_method_changed_at`), não da criação: cash antigo
  trocado para Pix não expira antes de gerar a cobrança.

## Deploy

Migration `d3e4f5a6b7c8` (aditiva: `orders.checkout_ref` +
`orders.payment_method_changed_at`, backfill do ref a partir de
`coupon_redemptions`) **antes** do deploy do código — o modelo passa a
selecionar as colunas novas em toda consulta de pedido.

Ordem: backup → `flask db upgrade` → deploy → smoke (trocar um pedido
pendente de teste e gerar a cobrança do novo método).
