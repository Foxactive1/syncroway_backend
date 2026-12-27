"""Troca de método de pagamento: grupo do checkout no pedido.

Colunas aditivas em orders: checkout_ref (grupo multi-loja do mesmo
checkout; backfill a partir de coupon_redemptions) e
payment_method_changed_at (prazo de expiração conta da troca).
Pedidos legados sem cupom ficam NULL: o grupo deles é inferido pela
cobrança consolidada quando existir, senão é o próprio pedido.

Revision ID: d3e4f5a6b7c8
Revises: c2d3e4f5a6b7
"""
from alembic import op
import sqlalchemy as sa

revision = "d3e4f5a6b7c8"
down_revision = "c2d3e4f5a6b7"
branch_labels = None
depends_on = None


def _columns(table):
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade():
    columns = _columns("orders")
    if "checkout_ref" not in columns:
        op.add_column("orders", sa.Column("checkout_ref", sa.String(64)))
    if "payment_method_changed_at" not in columns:
        op.add_column("orders",
                      sa.Column("payment_method_changed_at", sa.DateTime()))
    indexes = {i["name"] for i in
               sa.inspect(op.get_bind()).get_indexes("orders")}
    if "ix_orders_checkout_ref" not in indexes:
        op.create_index("ix_orders_checkout_ref", "orders", ["checkout_ref"])
    # Backfill: pedidos legados com cupom já compartilham o checkout_ref
    # nas linhas de coupon_redemptions do mesmo checkout.
    op.execute(
        "UPDATE orders SET checkout_ref = ("
        "SELECT cr.checkout_ref FROM coupon_redemptions cr "
        "WHERE cr.order_id = orders.id LIMIT 1) "
        "WHERE checkout_ref IS NULL AND EXISTS ("
        "SELECT 1 FROM coupon_redemptions cr WHERE cr.order_id = orders.id)"
    )


def downgrade():
    op.drop_index("ix_orders_checkout_ref", table_name="orders")
    op.drop_column("orders", "payment_method_changed_at")
    op.drop_column("orders", "checkout_ref")
