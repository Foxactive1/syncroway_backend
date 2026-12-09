"""Add non-destructive audit fields needed by Asaas consolidated PIX.

Revision ID: f6a7b8c9d0e1
Revises: e5a6b7c8d9e0

Columns are added nullable, backfilled in place, and populated by SQLAlchemy
client defaults for all new records. No existing checkout/event/order is deleted.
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

    op.add_column(
        "orders",
        sa.Column("discount_amount", sa.Numeric(12, 2), nullable=True),
    )
    op.execute(
        "UPDATE orders SET discount_amount = 0.00 WHERE discount_amount IS NULL"
    )

    op.add_column(
        "asaas_webhook_events",
        sa.Column("processed_status", sa.String(length=20), nullable=True),
    )
    op.execute(
        "UPDATE asaas_webhook_events "
        "SET processed_status = 'done' WHERE processed_status IS NULL"
    )
    op.create_index(
        "ix_asaas_webhook_events_processed_status",
        "asaas_webhook_events",
        ["processed_status"],
    )


def downgrade():
    op.drop_index(
        "ix_asaas_webhook_events_processed_status",
        table_name="asaas_webhook_events",
    )
    op.drop_column("asaas_webhook_events", "processed_status")
    op.drop_column("orders", "discount_amount")
    op.drop_column("asaas_checkout_orders", "updated_at")
    op.drop_column("asaas_checkout_orders", "created_at")
