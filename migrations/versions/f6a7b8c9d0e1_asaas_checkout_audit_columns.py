"""Backfill and align schema for Asaas consolidated PIX and current models.

Revision ID: f6a7b8c9d0e1
Revises: e5a6b7c8d9e0

All changes are additive or in-place schema alignment. Existing business rows
are retained; nullable legacy values are backfilled before NOT NULL changes.
"""
from alembic import op
import sqlalchemy as sa

revision = "f6a7b8c9d0e1"
down_revision = "e5a6b7c8d9e0"
branch_labels = None
depends_on = None

FK_NAMING = {
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
}


def upgrade():
    # Audit timestamps for existing consolidated-checkout allocations.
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

    # Idempotency/audit status for historical webhook events.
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
        batch.create_index(
            "ix_asaas_webhook_events_processed_status", ["processed_status"]
        )

    # Discount is zero for historical orders that predate coupon support.
    op.add_column(
        "orders",
        sa.Column("discount_amount", sa.Numeric(12, 2), nullable=True),
    )
    op.execute(
        "UPDATE orders SET discount_amount = 0.00 WHERE discount_amount IS NULL"
    )
    # Existing legacy order codes are preserved; only NULL codes are backfilled.
    op.execute(
        "UPDATE orders SET code = 'SW-LEGACY-' || CAST(id AS VARCHAR(14)) "
        "WHERE code IS NULL"
    )

    # Match current model length/nullability and explicit nullable FK semantics.
    with op.batch_alter_table(
        "orders", naming_convention=FK_NAMING
    ) as batch:
        batch.alter_column(
            "code",
            existing_type=sa.String(length=20),
            type_=sa.String(length=24),
            existing_nullable=True,
            nullable=False,
        )
        batch.alter_column(
            "discount_amount",
            existing_type=sa.Numeric(12, 2),
            nullable=False,
        )
        batch.drop_constraint(
            "fk_orders_service_request_id_service_requests",
            type_="foreignkey",
        )
        batch.create_foreign_key(
            "fk_orders_service_request_id_service_requests",
            "service_requests", ["service_request_id"], ["id"],
            ondelete="SET NULL",
        )
        batch.drop_constraint(
            "fk_orders_coupon_id_coupons", type_="foreignkey"
        )
        batch.create_foreign_key(
            "fk_orders_coupon_id_coupons",
            "coupons", ["coupon_id"], ["id"],
            ondelete="SET NULL",
        )

    # Coupon redemption is an audit ledger: references must be RESTRICTed.
    # Add the two composite indexes declared by CouponRedemption.__table_args__.
    with op.batch_alter_table(
        "coupon_redemptions", naming_convention=FK_NAMING
    ) as batch:
        batch.drop_constraint(
            "fk_coupon_redemptions_coupon_id_coupons",
            type_="foreignkey",
        )
        batch.create_foreign_key(
            "fk_coupon_redemptions_coupon_id_coupons",
            "coupons", ["coupon_id"], ["id"], ondelete="RESTRICT",
        )
        batch.drop_constraint(
            "fk_coupon_redemptions_user_id_users",
            type_="foreignkey",
        )
        batch.create_foreign_key(
            "fk_coupon_redemptions_user_id_users",
            "users", ["user_id"], ["id"], ondelete="RESTRICT",
        )
        batch.drop_constraint(
            "fk_coupon_redemptions_order_id_orders",
            type_="foreignkey",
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

    # SQLAlchemy models this as a unique index, not a table-level constraint.
    with op.batch_alter_table("media_assets") as batch:
        batch.drop_constraint("uq_media_assets_slug", type_="unique")
        batch.create_index("ix_media_assets_slug", ["slug"], unique=True)


def downgrade():
    # Revert only this revision's schema changes. Backfilled business values
    # are intentionally retained; removing a column does not delete orders.
    with op.batch_alter_table("media_assets") as batch:
        batch.drop_index("ix_media_assets_slug")
        batch.create_unique_constraint("uq_media_assets_slug", ["slug"])

    with op.batch_alter_table(
        "coupon_redemptions", naming_convention=FK_NAMING
    ) as batch:
        batch.drop_index("ix_coupon_redemption_checkout")
        batch.drop_index("ix_coupon_redemption_coupon_user")
        batch.drop_constraint(
            "fk_coupon_redemptions_order_id_orders",
            type_="foreignkey",
        )
        batch.create_foreign_key(
            "fk_coupon_redemptions_order_id_orders",
            "orders", ["order_id"], ["id"],
        )
        batch.drop_constraint(
            "fk_coupon_redemptions_user_id_users",
            type_="foreignkey",
        )
        batch.create_foreign_key(
            "fk_coupon_redemptions_user_id_users",
            "users", ["user_id"], ["id"],
        )
        batch.drop_constraint(
            "fk_coupon_redemptions_coupon_id_coupons",
            type_="foreignkey",
        )
        batch.create_foreign_key(
            "fk_coupon_redemptions_coupon_id_coupons",
            "coupons", ["coupon_id"], ["id"],
        )

    with op.batch_alter_table(
        "orders", naming_convention=FK_NAMING
    ) as batch:
        batch.drop_constraint(
            "fk_orders_coupon_id_coupons", type_="foreignkey"
        )
        batch.create_foreign_key(
            "fk_orders_coupon_id_coupons",
            "coupons", ["coupon_id"], ["id"],
        )
        batch.drop_constraint(
            "fk_orders_service_request_id_service_requests",
            type_="foreignkey",
        )
        batch.create_foreign_key(
            "fk_orders_service_request_id_service_requests",
            "service_requests", ["service_request_id"], ["id"],
        )
        batch.alter_column(
            "discount_amount",
            existing_type=sa.Numeric(12, 2),
            nullable=True,
        )
        batch.alter_column(
            "code",
            existing_type=sa.String(length=24),
            type_=sa.String(length=20),
            existing_nullable=False,
            nullable=True,
        )

    with op.batch_alter_table("asaas_webhook_events") as batch:
        batch.drop_index("ix_asaas_webhook_events_processed_status")
        batch.drop_column("processed_status")
    op.drop_column("orders", "discount_amount")
    with op.batch_alter_table("asaas_checkout_orders") as batch:
        batch.alter_column(
            "updated_at", existing_type=sa.DateTime(), nullable=True
        )
        batch.alter_column(
            "created_at", existing_type=sa.DateTime(), nullable=True
        )
