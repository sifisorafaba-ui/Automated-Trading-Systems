"""opportunity key: one trade per setup and account, whichever strategy found it

Only adds nullable columns and indexes, so workers on the previous code keep running.

Revision ID: 0008
Revises: 0007
"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0008"
down_revision: str | Sequence[str] | None = "0007"
branch_labels = None
depends_on = None

USES_SETUP = sa.text("opportunity_key IS NOT NULL AND status <> 'rejected'")


def upgrade() -> None:
    op.add_column("trading_signals", sa.Column("opportunity_key", sa.String(120), nullable=True))
    op.create_index(op.f("ix_trading_signals_opportunity_key"), "trading_signals",
                    ["opportunity_key"])
    op.add_column("trades", sa.Column("opportunity_key", sa.String(120), nullable=True))
    op.create_index("uq_trades_account_opportunity", "trades", ["account_id", "opportunity_key"],
                    unique=True, postgresql_where=USES_SETUP, sqlite_where=USES_SETUP)


def downgrade() -> None:
    op.drop_index("uq_trades_account_opportunity", table_name="trades")
    op.drop_column("trades", "opportunity_key")
    op.drop_index(op.f("ix_trading_signals_opportunity_key"), table_name="trading_signals")
    op.drop_column("trading_signals", "opportunity_key")
