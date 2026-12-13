"""Create payment_charges/payment_webhook_events and relax split columns.

Os models PaymentCharge e PaymentWebhookEvent entraram em
app/models/__init__.py sem migration correspondente, e as colunas
split_wallet_id/split_percent de asaas_payments passaram a ser
nullable (só preenchidas com ASAAS_SPLIT_ENABLED=true).

Revision ID: a7c9e2f4b6d8
Revises: f6a7b8c9d0e1
"""
from alembic import op
import sqlalchemy as sa

revision = "a7c9e2f4b6d8"
down_revision = "f6a7b8c9d0e1"
branch_labels = None
depends_on = None


def _tables():
    return sa.inspect(op.get_bind()).get_table_names()


def upgrade():
    existing = _tables()
    if "payment_charges" not in existing:
        op.create_table(
            "payment_charges",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("order_id", sa.Integer(),
                      sa.ForeignKey("orders.id"), nullable=False),
            sa.Column("method", sa.String(length=20), nullable=False),
            sa.Column("status", sa.String(length=20), nullable=False),
            sa.Column("amount", sa.Numeric(precision=14, scale=2),
                      nullable=False),
            sa.Column("asaas_payment_id", sa.String(length=64)),
            sa.Column("asaas_customer_id", sa.String(length=64)),
            sa.Column("invoice_url", sa.Text()),
            sa.Column("pix_payload", sa.Text()),
            sa.Column("pix_qr_image", sa.Text()),
            sa.Column("pix_expires_at", sa.DateTime()),
            sa.Column("due_date", sa.Date()),
            sa.Column("paid_at", sa.DateTime()),
            sa.Column("raw_response", sa.JSON()),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
        )
        op.create_index("ix_payment_charges_order_id",
                        "payment_charges", ["order_id"])
        op.create_index("ix_payment_charges_status",
                        "payment_charges", ["status"])
        op.create_index("ix_payment_charges_asaas_payment_id",
                        "payment_charges", ["asaas_payment_id"], unique=True)
    if "payment_webhook_events" not in existing:
        op.create_table(
            "payment_webhook_events",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("event_id", sa.String(length=160),
                      nullable=False),
            sa.Column("event", sa.String(length=80), nullable=False),
            sa.Column("asaas_payment_id", sa.String(length=64)),
            sa.Column("payload", sa.JSON(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
        )
        op.create_index("ix_payment_webhook_events_event_id",
                        "payment_webhook_events", ["event_id"], unique=True)
        op.create_index("ix_payment_webhook_events_asaas_payment_id",
                        "payment_webhook_events", ["asaas_payment_id"])
    # Split desligado não preenche wallet/percent: colunas nullable.
    with op.batch_alter_table("asaas_payments") as batch:
        batch.alter_column("split_wallet_id",
                           existing_type=sa.String(length=100),
                           nullable=True)
        batch.alter_column("split_percent",
                           existing_type=sa.Numeric(precision=8, scale=4),
                           nullable=True)


def downgrade():
    # Não reimpor NOT NULL (linhas sem split quebrariam) nem dropar
    # tabelas com dados de cobrança; downgrade é no-op deliberado.
    pass
