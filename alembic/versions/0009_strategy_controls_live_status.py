"""per-strategy trading switch, and the live status the workers publish for the dashboard

The strict strategy starts switched ON because it could already trade; this changes nothing for
it. A strategy without a row is off. Only adds tables, so workers on the previous code keep
running.

Revision ID: 0009
Revises: 0008
"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0009"
down_revision: str | Sequence[str] | None = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    t = op.create_table(
        "strategy_controls",
        sa.Column("name", sa.String(50), nullable=False),
        sa.Column("trading_enabled", sa.Boolean(), nullable=False),
        sa.Column("reason", sa.String(200), nullable=True),
        sa.Column("updated_by", sa.String(100), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(),
                  nullable=False),
        sa.PrimaryKeyConstraint("name", name=op.f("pk_strategy_controls")))
    op.bulk_insert(t, [{"name": "mtf_price_action", "trading_enabled": True,
                        "updated_by": "migration 0009"}])
    op.create_table(
        "live_status",
        sa.Column("key", sa.String(40), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("data", sa.JSON().with_variant(postgresql.JSONB(), "postgresql"),
                  nullable=False),
        sa.PrimaryKeyConstraint("key", name=op.f("pk_live_status")))


def downgrade() -> None:
    op.drop_table("live_status")
    op.drop_table("strategy_controls")
