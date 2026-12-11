"""Forward-only alignment of legacy columns, indexes and foreign keys.

Revision ID: b8c9d0e1f2a3
Revises: a7b8c9d0e1f2

This revision intentionally preserves the historical f6a7b8c9d0e1 revision.
It aligns databases that have already stamped that revision without replaying it.
"""
from alembic import op
import sqlalchemy as sa

revision = "b8c9d0e1f2a3"
down_revision = "a7b8c9d0e1f2"
branch_labels = None
depends_on = None

FK_NAMING = {
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
}


def upgrade():
    # Backfill audit fields added nullable by the historical revision.
    op.execute(
        "UPDATE asaas_checkout_orders SET created_at = CURRENT_TIMESTAMP "
        "WHERE created_at IS NULL"
    )
    op.execute(
        "UPDATE asaas_checkout_orders SET updated_at = CURRENT_TIMESTAMP "
        "WHERE updated_at IS NULL"
    )
    with op.batch_alter_table("asaas_checkout_orders") as batch:
        batch.alter_column("created_at", existing_type=sa.DateTime(), nullable=False)
        batch.alter_column("updated_at", existing_type=sa.DateTime(), nullable=False)

    op.execute(
        "UPDATE asaas_webhook_events SET processed_status = 'done' "
        "WHERE processed_status IS NULL"
    )
    with op.batch_alter_table("asaas_webhook_events") as batch:
        batch.alter_column(
            "processed_status", existing_type=sa.String(length=20), nullable=False
        )

    # Preserve old order identifiers; backfill only NULL values.
    op.execute(
        "UPDATE orders SET code = 'SW-LEGACY-' || CAST(id AS VARCHAR(14)) "
        "WHERE code IS NULL"
    )
    op.execute(
        "UPDATE orders SET discount_amount = 0.00 WHERE discount_amount IS NULL"
    )
    with op.batch_alter_table("orders", naming_convention=FK_NAMING) as batch:
        batch.alter_column(
            "code", existing_type=sa.String(length=20),
            type_=sa.String(length=24), existing_nullable=True, nullable=False,
        )
        batch.alter_column(
            "discount_amount", existing_type=sa.Numeric(12, 2), nullable=False
        )
        batch.drop_constraint(
            "fk_orders_service_request_id_service_requests", type_="foreignkey"
        )
        batch.create_foreign_key(
            "fk_orders_service_request_id_service_requests",
            "service_requests", ["service_request_id"], ["id"], ondelete="SET NULL",
        )
        batch.drop_constraint("fk_orders_coupon_id_coupons", type_="foreignkey")
        batch.create_foreign_key(
            "fk_orders_coupon_id_coupons", "coupons", ["coupon_id"], ["id"],
            ondelete="SET NULL",
        )

    # Coupon redemptions are an audit ledger: referenced rows cannot be deleted.
    with op.batch_alter_table("coupon_redemptions", naming_convention=FK_NAMING) as batch:
        batch.drop_constraint(
            "fk_coupon_redemptions_coupon_id_coupons", type_="foreignkey"
        )
        batch.create_foreign_key(
            "fk_coupon_redemptions_coupon_id_coupons",
            "coupons", ["coupon_id"], ["id"], ondelete="RESTRICT",
        )
        batch.drop_constraint(
            "fk_coupon_redemptions_user_id_users", type_="foreignkey"
        )
        batch.create_foreign_key(
            "fk_coupon_redemptions_user_id_users",
            "users", ["user_id"], ["id"], ondelete="RESTRICT",
        )
        batch.drop_constraint(
            "fk_coupon_redemptions_order_id_orders", type_="foreignkey"
        )
        batch.create_foreign_key(
            "fk_coupon_redemptions_order_id_orders",
            "orders", ["order_id"], ["id"], ondelete="RESTRICT",
        )
        batch.create_index(
            "ix_coupon_redemption_coupon_user", ["coupon_id", "user_id"]
        )
        batch.create_index(
            "ix_coupon_redemption_checkout", ["coupon_id", "checkout_ref"]
        )

    # Model declares a unique index rather than a table-level unique constraint.
    with op.batch_alter_table("media_assets") as batch:
        batch.drop_constraint("uq_media_assets_slug", type_="unique")
        batch.create_index("ix_media_assets_slug", ["slug"], unique=True)


def downgrade():
    # Avoid truncating legacy codes or weakening audit references implicitly.
    connection = op.get_bind()
    long_codes = connection.execute(sa.text(
        "SELECT COUNT(*) FROM orders WHERE length(code) > 20"
    )).scalar_one()
    if long_codes:
        raise RuntimeError("Cannot downgrade: order codes longer than 20 characters exist")

    with op.batch_alter_table("media_assets") as batch:
        batch.drop_index("ix_media_assets_slug")
        batch.create_unique_constraint("uq_media_assets_slug", ["slug"])

    with op.batch_alter_table("coupon_redemptions", naming_convention=FK_NAMING) as batch:
        batch.drop_index("ix_coupon_redemption_checkout")
        batch.drop_index("ix_coupon_redemption_coupon_user")
        batch.drop_constraint("fk_coupon_redemptions_order_id_orders", type_="foreignkey")
        batch.create_foreign_key(
            "fk_coupon_redemptions_order_id_orders", "orders", ["order_id"], ["id"]
        )
        batch.drop_constraint("fk_coupon_redemptions_user_id_users", type_="foreignkey")
        batch.create_foreign_key(
            "fk_coupon_redemptions_user_id_users", "users", ["user_id"], ["id"]
        )
        batch.drop_constraint("fk_coupon_redemptions_coupon_id_coupons", type_="foreignkey")
        batch.create_foreign_key(
            "fk_coupon_redemptions_coupon_id_coupons", "coupons", ["coupon_id"], ["id"]
        )

    with op.batch_alter_table("orders", naming_convention=FK_NAMING) as batch:
        batch.drop_constraint("fk_orders_coupon_id_coupons", type_="foreignkey")
        batch.create_foreign_key(
            "fk_orders_coupon_id_coupons", "coupons", ["coupon_id"], ["id"]
        )
        batch.drop_constraint(
            "fk_orders_service_request_id_service_requests", type_="foreignkey"
        )
        batch.create_foreign_key(
            "fk_orders_service_request_id_service_requests",
            "service_requests", ["service_request_id"], ["id"],
        )
        batch.alter_column(
            "discount_amount", existing_type=sa.Numeric(12, 2), nullable=True
        )
        batch.alter_column(
            "code", existing_type=sa.String(length=24), type_=sa.String(length=20),
            existing_nullable=False, nullable=True,
        )

    with op.batch_alter_table("asaas_webhook_events") as batch:
        batch.alter_column(
            "processed_status", existing_type=sa.String(length=20), nullable=True
        )
    with op.batch_alter_table("asaas_checkout_orders") as batch:
        batch.alter_column("updated_at", existing_type=sa.DateTime(), nullable=True)
        batch.alter_column("created_at", existing_type=sa.DateTime(), nullable=True)
