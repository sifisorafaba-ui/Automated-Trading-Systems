"""(8) Trade Execution Engine and (9) Trade Monitoring Service.

Execution: submit with SL/TP in the request, then VERIFY the actual broker position and its
stop. A position whose stop cannot be confirmed within `protection_timeout_s` is marked
UNPROTECTED and the emergency procedure runs (retry attach SL -> close position -> alert).

Monitoring runs independently of the dashboard: reconciles DB vs broker positions, re-verifies
stops, applies break-even/trailing/partial-close rules, enforces daily-loss/drawdown lockouts,
and keeps running during news blackouts and emergency stops.
"""

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class ExecutionOutcome:
    trade_id: int | None
    status: str  # open | rejected | failed | unprotected_closed
    message: str


@dataclass(frozen=True)
class ReconciliationReport:
    account_id: int
    matched: int
    missing_in_broker: list[int]  # trade ids we think are open but broker doesn't have
    unknown_in_broker: list[int]  # broker tickets with our magic number but no trade row
    unprotected: list[int]  # broker tickets with no stop-loss


class ExecutionEngine(Protocol):
    def execute(self, signal_id: int, reservation_id: int) -> ExecutionOutcome: ...


class TradeMonitor(Protocol):
    def reconcile(self, account_id: int) -> ReconciliationReport: ...
    def verify_protection(self, account_id: int) -> list[int]: ...
    def manage_open_trades(self, account_id: int) -> None: ...
    def close_all(self, account_id: int | None, actor: str, reason: str) -> list[int]:
        """Explicit operator action, separate from emergency stop."""
        ...
