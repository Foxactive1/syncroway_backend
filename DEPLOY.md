# SyncroWay: homologação e produção

## API no Render

Importe o repositório como Web Service ou use `render.yaml` (nenhum deploy é feito por este documento). Build: `pip install -r requirements.txt`. Start: `gunicorn run:app --bind 0.0.0.0:$PORT --workers 2 --threads 4 --timeout 60`. Migrações: `python -m flask --app run:app db upgrade` uma vez por release, antes de iniciar os workers. Se seu plano não oferecer pre-deploy, execute em job/console de release antes do start; não rode migrações simultaneamente em cada worker.

Configure APP_ENV=production, DATABASE_URL PostgreSQL com TLS, SECRET_KEY aleatória, CORS_ORIGINS com domínio exato do frontend e RATELIMIT_STORAGE_URI com Redis compartilhado. SQLite e limiter em memória são recusados em produção. PROXY_HOPS=1 confia em exatamente um proxy de entrada (Render) para IP/protocolo; use 0 se a API for acessada diretamente, para não confiar em cabeçalhos enviados pelo cliente. Não rode seed de demonstração no banco comercial. Crie contas administrativas com senha individual via processo operacional controlado.

O banco SQLite removido do versionamento não é apagado de computadores já existentes. A remoção não apaga o histórico Git; revise os dados antigos e troque credenciais de demonstração se elas foram reutilizadas.

## Migrações existentes

A revisão b1995c5a0eea era cópia da baseline 3bce94637dbf. Agora é uma revisão de compatibilidade sem DDL; ambas IDs foram mantidas. Um banco vazio instala normalmente. Em banco existente, faça backup, consulte `db current` e compare o schema. Se foi criado com `db.create_all()` e não tem revisão, **somente após verificar que todas as tabelas/colunas correspondem aos modelos**, faça `db stamp b1995c5a0eea` e `db check`. Não use stamp para esconder diferenças nem apague tabelas para corrigir migrações.

## Pagamentos

Inicialmente ASAAS_ENABLED=false: o checkout online fica indisponível. Para homologar Pix, configure ASAAS_ENABLED=true, ASAAS_ENV=sandbox, ASAAS_API_KEY e ASAAS_WEBHOOK_TOKEN (token aleatório de 32+ caracteres, diferente da API Key). Configure o webhook HTTPS em `/api/webhooks/asaas`, enviando o token configurado no header `asaas-access-token`. Use ambientes e credenciais separados para Sandbox e Produção. Habilite Split de Pagamento na conta principal Asaas (Integrações > Segurança), configure e verifique as carteiras de cada loja via `/api/admin/payments/store-wallets/<store_id>` antes de habilitar vendas.

### Contrato Pix consolidado

O frontend cria os pedidos pelo `POST /api/checkout` e redireciona os IDs para `pagamento.html`. O cliente informa CPF/CNPJ uma vez e o backend cria uma única cobrança Asaas para todos os pedidos selecionados:

- `POST /api/payments/checkouts` — corpo `{"order_ids":[1,2],"cpf_cnpj":"..." }`; retorna o ID local do checkout, estado, total e alocação.
- `GET /api/payments/checkouts/<id>` — consulta o estado e os pedidos vinculados.
- `GET /api/payments/checkouts/<id>/pix` — consulta `/v3/payments/{paymentId}/pixQrCode` no Asaas e retorna `encodedImage`, `payload` e `expirationDate`.

Todos os pedidos devem pertencer ao mesmo cliente, estar pendentes, usar Pix e não ter cobrança individual nem checkout anterior. O backend grava o checkout e seus vínculos antes da chamada externa; em timeout ou resposta ambígua, o estado fica `unknown` e o frontend não tenta criar outra cobrança. A conciliação deve ocorrer antes de qualquer nova tentativa.

O webhook `/api/webhooks/asaas` valida `asaas-access-token`, deduplica pelo ID do evento e atualiza todos os pedidos vinculados. Eventos não conciliados retornam 503 para que o Asaas tente novamente. Trate e valide na Sandbox: `PAYMENT_RECEIVED`, `PAYMENT_CONFIRMED`, `PAYMENT_OVERDUE`, `PAYMENT_DELETED`, reembolso, `PAYMENT_SPLIT_DONE`, `PAYMENT_SPLIT_DIVERGENCE_BLOCK`, `PAYMENT_SPLIT_DIVERGENCE_BLOCK_FINISHED` e callbacks duplicados/atrasados. Divergência de split exige revisão manual; `PAYMENT_SPLIT_DONE` confirma a liquidação do split, não a disponibilidade final do saldo. O redirecionamento do navegador não confirma pagamento; somente o webhook ou conciliação autenticada pode fazê-lo.

### Regras do split

O split usa valores fixos por carteira verificada: 88% do subtotal de mercadorias de cada loja vai para a respectiva carteira; 12% fica com a plataforma. A taxa de entrega não é incluída no split da loja: permanece na conta recebedora e é registrada no ledger para conciliação do motorista após atribuição e conclusão da entrega. O registro de recebível não comprova transferência bancária. O Asaas valida os valores fixos contra o `netValue` (valor líquido após tarifas), não apenas contra o total bruto. Portanto, confirme na Sandbox que a soma dos splits de 88% cabe no `netValue`; a comissão de 12% e o frete retido na conta emissora precisam cobrir as tarifas. Caso contrário, o Asaas pode bloquear o split e emitir `PAYMENT_SPLIT_DIVERGENCE_BLOCK`. Taxas Asaas podem reduzir o saldo líquido disponível; valide os valores efetivos na Sandbox e defina contratualmente quem absorve essas tarifas.

Para conciliação operacional de checkout consolidado, admin usa `POST /api/admin/payments/checkouts/<id>/reconcile` com `{"external_id":"pay_..." }`; o backend confere referência externa e valor antes de atualizar todos os pedidos. Para cancelar uma cobrança consolidada pendente, admin usa `POST /api/admin/payments/checkouts/<id>/cancel`; o estoque só é liberado após remoção confirmada no Asaas.

As rotas individuais `/api/payments/orders/<id>` permanecem para conciliação de cobranças antigas, mas novos pagamentos Pix devem usar o checkout consolidado. Não ofereça boleto ou cartão online enquanto não houver contrato e implementação correspondentes.

- Cancelamento de pedido com cobrança emitida exige conciliação no gateway; não libere estoque apenas por timeout ou expiração local.
- `PAYMENT_OVERDUE` não libera estoque: uma cobrança vencida ainda pode ser paga.
- `PAYMENT_DELETED` libera a reserva somente após confirmação de remoção no gateway.
- Reembolso parcial, chargeback ou pagamento após cancelamento exigem revisão operacional.
- Pagamento na entrega: admin POST `/api/admin/orders/<id>/confirm-offline-payment`, corpo `{"reference":"comprovante..." }`. A confirmação gera auditoria.

## Monitoramento e backup

`/api/health` verifica processo; `/api/ready` verifica conexão e tabela de pedidos. Configure monitor HTTPS para readiness e alertas de 5xx/cobranças inconclusivas nos logs. Não registrar tokens/documentos em logs de integração.

Provisione backups automáticos no provedor PostgreSQL e teste restauração em banco separado. Para exportação manual use `pg_dump --format=custom --file=syncroway-backup.dump` com conexão via variáveis PGHOST, PGPORT, PGUSER, PGPASSWORD, PGDATABASE e PGSSLMODE=require, sem senha na linha de comando. Guarde o dump cifrado fora do servidor da API. Restore em banco de homologação: `pg_restore --no-owner --dbname=<banco_separado> syncroway-backup.dump`. Não restaure sobre produção sem plano de recuperação e backup recente.

A CI valida testes e migrações PostgreSQL. Antes da abertura comercial, execute a jornada dos cinco perfis e confirme estoque, pedidos, valores e entregas no ambiente publicado.
