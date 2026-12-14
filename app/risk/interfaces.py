"""(6) Risk Management Engine — see app/risk/engine.py for the gates and modes,
app/risk/sizing.py for position sizing.

Lifecycle of risk for one signal (Phase 6 drives the last steps):

    CONFIRMED signal -> RiskEngine.evaluate(mode='enforce') -> approved?
        yes -> RiskReservation RESERVED (atomic with the portfolio checks)
               -> order filled and stop verified -> activate() -> ACTIVE
               -> position closed / order failed  -> release()  -> RELEASED
        no  -> RiskDecision row with the failing gate; nothing reserved
    RESERVED with no trade after the timeout -> release_stale() -> RELEASED
"""

from app.risk.engine import BrokerCalc, RiskEngine, activate, release, release_stale

__all__ = ["BrokerCalc", "RiskEngine", "activate", "release", "release_stale"]
