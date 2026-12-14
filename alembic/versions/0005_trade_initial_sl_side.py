"""trades: stop-side rule applies to the initial stop, so break-even/trailing can move the
current stop to or past the entry.

Revision ID: 0005
Revises: 0004
"""
from collections.abc import Sequence

from alembic import op

revision: str = "0005"
down_revision: str | Sequence[str] | None = "0004"
branch_labels = None
depends_on = None

OLD = ("(direction = 'BUY' AND stop_loss < requested_price) OR "
       "(direction = 'SELL' AND stop_loss > requested_price)")
NEW = ("(direction = 'BUY' AND initial_stop_loss < requested_price) OR "
       "(direction = 'SELL' AND initial_stop_loss > requested_price)")


def upgrade() -> None:
    with op.batch_alter_table("trades") as batch:
        batch.drop_constraint(op.f("ck_trades_sl_side"), type_="check")
        batch.create_check_constraint("initial_sl_side", NEW)


def downgrade() -> None:
    with op.batch_alter_table("trades") as batch:
        batch.drop_constraint(op.f("ck_trades_initial_sl_side"), type_="check")
        batch.create_check_constraint("sl_side", OLD)
