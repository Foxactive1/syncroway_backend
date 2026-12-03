"""Enforce the marketplace's 12% platform commission policy.

Revision ID: d4b7e9a1c2f3
Revises: c8f31a2d7e90
"""
from alembic import op

revision = "d4b7e9a1c2f3"
down_revision = "c8f31a2d7e90"
branch_labels = None
depends_on = None


def upgrade():
    # The marketplace commission is a platform-wide rule, not a per-store
    # legacy default. Normalize existing stores so service orders use 12% too.
    op.execute("UPDATE stores SET commission_rate = 0.1200")


def downgrade():
    # Historic per-store commission rates are not recoverable after
    # normalization. Keep the 12% policy rather than restoring an incorrect
    # legacy rate.
    pass
