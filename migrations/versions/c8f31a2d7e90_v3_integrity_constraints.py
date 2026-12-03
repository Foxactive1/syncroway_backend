"""Add v3 integrity constraints for order item type.

Revision ID: c8f31a2d7e90
Revises: 91c4d7e2a610
"""
from alembic import op

revision = "c8f31a2d7e90"
down_revision = "91c4d7e2a610"
branch_labels = None
depends_on = None


def upgrade():
    # Batch mode supports SQLite test/development databases and PostgreSQL.
    with op.batch_alter_table("order_items") as batch:
        batch.create_check_constraint(
            "ck_order_item_type_matches_subject",
            "(item_type = 'product' AND product_id IS NOT NULL AND service_id IS NULL) OR "
            "(item_type = 'service' AND service_id IS NOT NULL AND product_id IS NULL)",
        )


def downgrade():
    with op.batch_alter_table("order_items") as batch:
        batch.drop_constraint(
            "ck_order_item_type_matches_subject",
            type_="check",
        )
