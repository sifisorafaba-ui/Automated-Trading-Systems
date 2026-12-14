"""(1) Market Data Service — pulls completed bars and quotes from a BrokerAdapter, validates them
(UTC timestamps, gaps, duplicates, high>=low, staleness) and persists to market_data."""

from datetime import datetime
from typing import Protocol

import pandas as pd

from app.domain import Timeframe


class MarketDataService(Protocol):
    def sync(self, broker_symbol_id: int, timeframe: Timeframe, lookback_bars: int) -> int:
        """Fetch and upsert completed bars; returns number of new bars stored."""
        ...

    def frame(self, broker_symbol_id: int, timeframe: Timeframe, bars: int,
              until: datetime | None = None) -> pd.DataFrame:
        """Completed bars as a DataFrame indexed by UTC open_time (for analysis/backtests)."""
        ...

    def is_fresh(self, broker_symbol_id: int, timeframe: Timeframe, now: datetime) -> bool:
        """False if the last stored bar is older than the timeframe allows. Stale = no trade."""
        ...
