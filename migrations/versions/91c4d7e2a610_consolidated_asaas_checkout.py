"""Persist consolidated Asaas PIX checkouts.

Revision ID: 91c4d7e2a610
Revises: 4b7e9d2a61c3
"""
from alembic import op
import sqlalchemy as sa

revision = "91c4d7e2a610"
down_revision = "4b7e9d2a61c3"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "asaas_checkout_payments",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("customer_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("external_id", sa.String(length=100), nullable=True),
        sa.Column("state", sa.String(length=30), nullable=False, server_default="creating"),
        sa.Column("billing_type", sa.String(length=20), nullable=False, server_default="PIX"),
        sa.Column("amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("invoice_url", sa.Text(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("external_id", name="uq_asaas_checkout_external_id"),
    )
    op.create_index("ix_asaas_checkout_payments_customer_id", "asaas_checkout_payments", ["customer_id"])
    op.create_index("ix_asaas_checkout_payments_state", "asaas_checkout_payments", ["state"])

    op.create_table(
        "asaas_checkout_orders",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("checkout_id", sa.Integer(), sa.ForeignKey("asaas_checkout_payments.id"), nullable=False),
        sa.Column("order_id", sa.Integer(), sa.ForeignKey("orders.id"), nullable=False),
        sa.Column("store_id", sa.Integer(), sa.ForeignKey("stores.id"), nullable=False),
        sa.Column("store_subtotal", sa.Numeric(12, 2), nullable=False),
        sa.Column("store_payout", sa.Numeric(12, 2), nullable=False),
        sa.Column("platform_commission", sa.Numeric(12, 2), nullable=False),
        sa.Column("delivery_fee", sa.Numeric(12, 2), nullable=False),
        sa.UniqueConstraint("checkout_id", "order_id", name="uq_asaas_checkout_order"),
        sa.UniqueConstraint("order_id", name="uq_asaas_order_checkout"),
        sa.CheckConstraint(
            "store_subtotal >= 0 AND store_payout >= 0 AND platform_commission >= 0 AND delivery_fee >= 0",
            name="ck_asaas_checkout_allocation_nonnegative",
        ),
    )
    op.create_index("ix_asaas_checkout_orders_checkout_id", "asaas_checkout_orders", ["checkout_id"])
    op.create_index("ix_asaas_checkout_orders_order_id", "asaas_checkout_orders", ["order_id"])
    op.create_index("ix_asaas_checkout_orders_store_id", "asaas_checkout_orders", ["store_id"])


def downgrade():
    op.drop_table("asaas_checkout_orders")
    op.drop_table("asaas_checkout_payments")
