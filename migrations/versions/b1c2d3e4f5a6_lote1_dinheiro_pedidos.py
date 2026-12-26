"""Lote 1 auditoria: dinheiro/pedidos.

Colunas aditivas: flags de devolução única (orders), confirmação cash
(deliveries), família do refresh token e marcador de split consolidado.
Refresh tokens antigos (texto puro) são apagados: usuários relogam uma vez.

Revision ID: b1c2d3e4f5a6
Revises: a7c9e2f4b6d8
"""
from alembic import op
import sqlalchemy as sa

revision = "b1c2d3e4f5a6"
down_revision = "a7c9e2f4b6d8"
branch_labels = None
depends_on = None


def _columns(table):
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def _add(table, column):
    if column.name not in _columns(table):
        op.add_column(table, column)


def upgrade():
    _add("orders", sa.Column("stock_returned", sa.Boolean(),
                             nullable=False, server_default="false"))
    _add("orders", sa.Column("coupon_returned", sa.Boolean(),
                             nullable=False, server_default="false"))
    _add("deliveries", sa.Column("cash_received_at", sa.DateTime()))
    if "cash_received_by_id" not in _columns("deliveries"):
        with op.batch_alter_table("deliveries") as batch:
            batch.add_column(sa.Column(
                "cash_received_by_id", sa.Integer(),
                sa.ForeignKey("users.id", name="fk_deliveries_cash_received_by"),
                nullable=True))
    _add("refresh_tokens", sa.Column("family_id", sa.String(length=64),
                                     nullable=True))
    _add("asaas_checkout_payments", sa.Column(
        "split_enabled", sa.Boolean(), nullable=False,
        server_default="false"))
    indexes = {i["name"] for i in
               sa.inspect(op.get_bind()).get_indexes("refresh_tokens")}
    if "ix_refresh_tokens_family_id" not in indexes:
        op.create_index("ix_refresh_tokens_family_id", "refresh_tokens",
                        ["family_id"])
    indexes = {i["name"] for i in
               sa.inspect(op.get_bind()).get_indexes("deliveries")}
    if "ix_deliveries_cash_received_by_id" not in indexes:
        op.create_index("ix_deliveries_cash_received_by_id", "deliveries",
                        ["cash_received_by_id"])
    # Pedidos já cancelados não devem devolver de novo.
    op.execute("UPDATE orders SET stock_returned = true, "
               "coupon_returned = true WHERE status = 'cancelled'")
    # Tokens em texto puro não valem mais (lookup agora é por hash).
    op.execute("DELETE FROM refresh_tokens")


def downgrade():
    op.drop_index("ix_deliveries_cash_received_by_id", table_name="deliveries")
    op.drop_index("ix_refresh_tokens_family_id", table_name="refresh_tokens")
    op.drop_column("asaas_checkout_payments", "split_enabled")
    op.drop_column("refresh_tokens", "family_id")
    op.drop_column("deliveries", "cash_received_by_id")
    op.drop_column("deliveries", "cash_received_at")
    op.drop_column("orders", "coupon_returned")
    op.drop_column("orders", "stock_returned")
