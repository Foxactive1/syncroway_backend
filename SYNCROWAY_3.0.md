# SyncroWay 3.0 — plano de evolução

## Objetivo

Evoluir o marketplace transacional mantendo compatibilidade com a API existente,
com o frontend atual e com os dados já persistidos no PostgreSQL/Neon.

## Princípios

- Mudanças aditivas e migráveis; nenhuma recriação automática de tabelas em produção.
- Checkout e pagamentos idempotentes, com valores calculados no servidor.
- Ledger de estoque e financeiro tratados como histórico imutável.
- Autorização por papel e propriedade do recurso em todas as operações sensíveis.
- Webhooks autenticados, deduplicados e conciliáveis.
- Toda alteração de domínio acompanhada de testes de regressão.

## Regras financeiras

- Comissão da plataforma: 12% sobre o subtotal dos produtos/serviços elegíveis.
- Repasse do lojista: 88% do subtotal elegível.
- Taxa de entrega: 100% destinada ao motorista responsável pela entrega.
- A taxa de entrega não integra a base de cálculo da comissão.
- Valores monetários devem ser calculados com Decimal e reconciliados em centavos.
- O rateio do Asaas deve ser conferido contra o total cobrado antes de criar a cobrança.

## Entregas por etapa

### 3.0.1 — integridade e histórico
- Restringir o tipo do item de pedido para corresponder ao FK de produto/serviço.
- Impedir exclusão em cascata do ledger de estoque.
- Criar migração Alembic aditiva e testes de regressão.

### 3.0.2 — financeiro e Asaas
- Persistir a alocação financeira por pedido, incluindo beneficiário/repasse do motorista
  quando a entrega for atribuída.
- Garantir idempotência de checkout, cobrança e webhook sob concorrência.
- Implementar conciliação de estados e trilha de auditoria de estorno.

### 3.0.3 — segurança e operação
- Armazenar somente hash dos refresh tokens e implementar rotação/revogação.
- Validar transições de status e concorrência de estoque/agendamento.
- Padronizar logs, métricas, health checks e testes de integração PostgreSQL.

## Estratégia de implantação

1. Executar testes e migrações em banco temporário.
2. Aplicar a migração em staging e validar dados existentes.
3. Conferir variáveis de ambiente e webhooks do Asaas Sandbox.
4. Validar PIX, QR Code, pagamento confirmado, duplicidade de webhook,
   cancelamento, estorno e repasse.
5. Promover para produção somente após aprovação do pipeline e conciliação financeira.

## Escopo desta primeira entrega

A branch `feature/syncroway-v3-hardening` inicia a etapa 3.0.1.
A versão não deve ser considerada pronta para produção até a conclusão das etapas
financeira, segurança e validação integrada com o frontend.
