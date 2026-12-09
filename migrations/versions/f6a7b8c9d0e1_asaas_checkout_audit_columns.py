"""Backfill audit columns required by consolidated Asaas payment processing.

Revision ID: f6a7b8c9d0e1
Revises: e5a6b7c8d9e0

This migration is additive: existing checkout links and webhook events are
retained, and audit timestamps/statuses are backfilled before NOT NULL is set.
"""
from alembic import op
import sqlalchemy as sa

revision = "f6a7b8c9d0e1"
down_revision = "e5a6b7c8d9e0"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "asaas_checkout_orders",
        sa.Column("created_at", sa.DateTime(), nullable=True),
    )
    op.add_column(
        "asaas_checkout_orders",
        sa.Column("updated_at", sa.DateTime(), nullable=True),
    )
    op.execute(
        "UPDATE asaas_checkout_orders "
        "SET created_at = CURRENT_TIMESTAMP WHERE created_at IS NULL"
    )
    op.execute(
        "UPDATE asaas_checkout_orders "
        "SET updated_at = CURRENT_TIMESTAMP WHERE updated_at IS NULL"
    )
    with op.batch_alter_table("asaas_checkout_orders") as batch:
        batch.alter_column(
            "created_at", existing_type=sa.DateTime(), nullable=False
        )
        batch.alter_column(
            "updated_at", existing_type=sa.DateTime(), nullable=False
        )

    # Existing orders receive a zero discount; no historical amount is changed.
    op.add_column(
        "orders",
        sa.Column("discount_amount", sa.Numeric(12, 2), nullable=True),
    )
    op.execute(
        "UPDATE orders SET discount_amount = 0.00 WHERE discount_amount IS NULL"
    )
    with op.batch_alter_table("orders") as batch:
        batch.alter_column(
            "discount_amount",
            existing_type=sa.Numeric(12, 2),
            nullable=False,
        )

    op.add_column(
        "asaas_webhook_events",
        sa.Column("processed_status", sa.String(length=20), nullable=True),
    )
    op.execute(
        "UPDATE asaas_webhook_events "
        "SET processed_status = 'done' WHERE processed_status IS NULL"
    )
    with op.batch_alter_table("asaas_webhook_events") as batch:
        batch.alter_column(
            "processed_status",
            existing_type=sa.String(length=20),
            nullable=False,
        )
    op.create_index(
        "ix_asaas_webhook_events_processed_status",
        "asaas_webhook_events",
        ["processed_status"],
    )


def downgrade():
    with op.batch_alter_table("orders") as batch:
        batch.drop_column("discount_amount")
    op.drop_index(
        "ix_asaas_webhook_events_processed_status",
        table_name="asaas_webhook_events",
    )
    with op.batch_alter_table("asaas_webhook_events") as batch:
        batch.drop_column("processed_status")
    with op.batch_alter_table("asaas_checkout_orders") as batch:
        batch.drop_column("updated_at")
        batch.drop_column("created_at")
