"""Allow card-on-delivery as an offline order payment method.

Revision ID: a7b8c9d0e1f2
Revises: f6a7b8c9d0e1
"""
from alembic import op

revision = "a7b8c9d0e1f2"
down_revision = "f6a7b8c9d0e1"
branch_labels = None
depends_on = None


def upgrade():
    # Rebuild the named check constraint without touching existing order rows.
    with op.batch_alter_table("orders") as batch:
        batch.drop_constraint("ck_order_payment_method_valid", type_="check")
        batch.create_check_constraint(
            "ck_order_payment_method_valid",
            "payment_method IS NULL OR payment_method IN "
            "('cash','pix','card_online','card_on_delivery')",
        )


def downgrade():
    # Refuse to remove support if any order already uses the method.
    op.execute(
        "DO $$ BEGIN IF EXISTS (SELECT 1 FROM orders "
        "WHERE payment_method = 'card_on_delivery') THEN "
        "RAISE EXCEPTION 'card_on_delivery orders exist; migrate them before downgrade'; "
        "END IF; END $$"
    )
    with op.batch_alter_table("orders") as batch:
        batch.drop_constraint("ck_order_payment_method_valid", type_="check")
        batch.create_check_constraint(
            "ck_order_payment_method_valid",
            "payment_method IS NULL OR payment_method IN ('cash','pix','card_online')",
        )
