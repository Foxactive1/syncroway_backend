"""Lote 2 auditoria: estorno/expiração/reemissão.

Colunas aditivas: saldo estornado (orders, asaas_payments,
asaas_checkout_payments) e referência/idempotência em transactions.
Check constraints de estado ganham partially_refunded/chargeback/
chargeback_review/refused.

Revision ID: c2d3e4f5a6b7
Revises: b1c2d3e4f5a6
"""
from alembic import op
import sqlalchemy as sa

revision = "c2d3e4f5a6b7"
down_revision = "b1c2d3e4f5a6"
branch_labels = None
depends_on = None

_PAYMENT_STATES = (
    "'creating','pending','paid','refunded','overdue','cancelled',"
    "'unknown','partial_refund_review','paid_after_cancel_review',"
    "'cancel_review','gateway_review','partially_refunded',"
    "'chargeback','chargeback_review','refused'"
)
_CHECKOUT_STATES = (
    "'creating','pending','paid','refunded','overdue','cancelled',"
    "'unknown','partial_refund_review','paid_after_cancel_review',"
    "'paid_after_refund_review','cancel_review','gateway_review',"
    "'partially_refunded','chargeback','chargeback_review','refused'"
)
_OLD_PAYMENT_STATES = (
    "'creating','pending','paid','refunded','overdue','cancelled',"
    "'unknown','partial_refund_review','paid_after_cancel_review',"
    "'cancel_review','gateway_review'"
)
_OLD_CHECKOUT_STATES = (
    "'creating','pending','paid','refunded','overdue','cancelled',"
    "'unknown','partial_refund_review','paid_after_cancel_review',"
    "'paid_after_refund_review','cancel_review','gateway_review'"
)


def _columns(table):
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def _add(table, column):
    if column.name not in _columns(table):
        op.add_column(table, column)


def _replace_state_check(table, name, states):
    checks = {c["name"] for c in
              sa.inspect(op.get_bind()).get_check_constraints(table)}
    with op.batch_alter_table(table) as batch:
        if name in checks:
            batch.drop_constraint(name, type_="check")
        batch.create_check_constraint(name, f"state IN ({states})")


def upgrade():
    for table in ("orders", "asaas_payments", "asaas_checkout_payments"):
        _add(table, sa.Column("refunded_amount", sa.Numeric(12, 2),
                              nullable=False, server_default="0"))
    _add("transactions", sa.Column("reference_type", sa.String(length=30)))
    _add("transactions", sa.Column("reference_key", sa.String(length=120)))
    indexes = {i["name"] for i in
               sa.inspect(op.get_bind()).get_indexes("transactions")}
    if "ix_transactions_reference_type" not in indexes:
        op.create_index("ix_transactions_reference_type", "transactions",
                        ["reference_type"])
    uniques = {u["name"] for u in
               sa.inspect(op.get_bind()).get_unique_constraints("transactions")}
    if "uq_transactions_reference_key" not in uniques and \
            "ix_transactions_reference_key" not in indexes:
        with op.batch_alter_table("transactions") as batch:
            batch.create_unique_constraint(
                "uq_transactions_reference_key", ["reference_key"])
    _replace_state_check("asaas_payments", "ck_asaas_payment_state_valid",
                         _PAYMENT_STATES)
    _replace_state_check("asaas_checkout_payments",
                         "ck_asaas_checkout_state_valid", _CHECKOUT_STATES)


def downgrade():
    _replace_state_check("asaas_checkout_payments",
                         "ck_asaas_checkout_state_valid",
                         _OLD_CHECKOUT_STATES)
    _replace_state_check("asaas_payments", "ck_asaas_payment_state_valid",
                         _OLD_PAYMENT_STATES)
    with op.batch_alter_table("transactions") as batch:
        batch.drop_constraint("uq_transactions_reference_key",
                              type_="unique")
        batch.drop_index("ix_transactions_reference_type")
    op.drop_column("transactions", "reference_key")
    op.drop_column("transactions", "reference_type")
    for table in ("asaas_checkout_payments", "asaas_payments", "orders"):
        op.drop_column(table, "refunded_amount")
