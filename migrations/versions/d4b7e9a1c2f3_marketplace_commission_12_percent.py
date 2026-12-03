"""Enforce the marketplace's 12% platform commission policy.

Revision ID: d4b7e9a1c2f3
Revises: c8f31a2d7e90
"""
from alembic import op
import sqlalchemy as sa

revision = "d4b7e9a1c2f3"
down_revision = "c8f31a2d7e90"
branch_labels = None
depends_on = None


def upgrade():
    # The marketplace commission is a platform-wide rule, not a per-store
    # legacy default. Normalize existing stores so service orders use 12% too.
    op.execute(
        sa.text("UPDATE stores SET commission_rate = :rate")
        .bindparams(rate=sa.Numeric(5, 4).bind_processor)
        if False else
        "UPDATE stores SET commission_rate = 0.1200"
    )


def downgrade():
    # Do not restore 10%: historic store-specific rates are not recoverable
    # after the normalization. The code/model default remains 12%.
    pass
