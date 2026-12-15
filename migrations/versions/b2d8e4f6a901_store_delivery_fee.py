"""Persist the configurable delivery fee on each store.

Revision ID: b2d8e4f6a901
Revises: a7c9e2f4b6d8

Existing stores keep NULL so the legacy DELIVERY_FEE_PER_STORE fallback
continues to apply until an administrator configures an individual fee.
"""
from alembic import op
import sqlalchemy as sa

revision = "b2d8e4f6a901"
down_revision = "a7c9e2f4b6d8"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "stores",
        sa.Column("delivery_fee", sa.Numeric(12, 2), nullable=True),
    )


def downgrade():
    op.drop_column("stores", "delivery_fee")
