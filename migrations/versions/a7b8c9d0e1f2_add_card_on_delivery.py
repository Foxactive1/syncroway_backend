"""Allow card-on-delivery as an offline order payment method.

Revision ID: a7b8c9d0e1f2
Revises: f6a7b8c9d0e1
"""
from alembic import op
import sqlalchemy as sa

revision = "a7b8c9d0e1f2"
down_revision = "f6a7b8c9d0e1"
branch_labels = None
depends_on = None


def upgrade():
    # Rebuild the named check constraint without touching existing order rows.
    existing = {
        item.get("name")
        for item in sa.inspect(op.get_bind()).get_check_constraints("orders")
    }
    with op.batch_alter_table("orders") as batch:
        if "ck_order_payment_method_valid" in existing:
            batch.drop_constraint("ck_order_payment_method_valid", type_="check")
        batch.create_check_constraint(
            "ck_order_payment_method_valid",
            "payment_method IS NULL OR payment_method IN "
            "('cash','pix','card_online','card_on_delivery')",
        )


def downgrade():
    # Refuse to remove support if any order already uses the method.
    connection = op.get_bind()
    existing = connection.execute(sa.text(
        "SELECT COUNT(*) FROM orders WHERE payment_method = 'card_on_delivery'"
    )).scalar_one()
    if existing:
        raise RuntimeError(
            "card_on_delivery orders exist; migrate them before downgrade"
        )
    existing_constraints = {
        item.get("name")
        for item in sa.inspect(op.get_bind()).get_check_constraints("orders")
    }
    with op.batch_alter_table("orders") as batch:
        if "ck_order_payment_method_valid" in existing_constraints:
            batch.drop_constraint("ck_order_payment_method_valid", type_="check")
        batch.create_check_constraint(
            "ck_order_payment_method_valid",
            "payment_method IS NULL OR payment_method IN ('cash','pix','card_online')",
        )
