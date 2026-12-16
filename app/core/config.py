"""Environment-based configuration.

Safety rules enforced here, at load time:
* automated trading defaults to OFF;
* live mode is refused unless LIVE_TRADING_ALLOWED is also set;
* risk limits must be positive and internally consistent.
"""

from enum import StrEnum
from functools import lru_cache

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class TradingMode(StrEnum):
    DEMO = "demo"
    LIVE = "live"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "Automated Trading System"
    environment: str = "development"
    log_level: str = "INFO"
    log_dir: str = "logs"

    database_url: str = "postgresql+psycopg://trading:change_me_local_only@localhost:5433/trading"

    # Safety switches
    trading_enabled: bool = False
    trading_mode: TradingMode = TradingMode.DEMO
    live_trading_allowed: bool = False

    # Default risk limits (percent of equity unless stated)
    risk_per_trade_pct: float = Field(1.0, gt=0, le=5)
    max_daily_loss_pct: float = Field(3.0, gt=0, le=50)
    max_drawdown_pct: float = Field(10.0, gt=0, le=100)
    max_combined_open_risk_pct: float = Field(2.0, gt=0, le=20)
    max_open_trades: int = Field(4, ge=1)
    max_trades_per_instrument: int = Field(1, ge=1)
    max_consecutive_losses: int = Field(3, ge=1)
    min_risk_reward: float = Field(2.0, gt=0)

    # Provisional, like the limits above. Same-direction risk across correlated instruments
    # (US30 + NAS100, or one instrument at both brokers) is capped at this.
    max_correlated_risk_pct: float = Field(1.5, gt=0, le=20)
    # Never commit more than this share of free margin to one new trade.
    max_margin_usage_pct: float = Field(50.0, gt=0, le=100)
    # A RESERVED reservation with no trade after this many minutes is released.
    reservation_timeout_min: int = Field(5, ge=1)
    # New entries need a quote and, for the portfolio limits, every other active account's
    # balance at most this old.
    risk_max_quote_age_s: int = Field(30, ge=2)
    risk_max_snapshot_age_s: int = Field(300, ge=30)
    # With no spread limit set for a symbol: refuse a trade while the spread is more than this many
    # times its recent median. 0 = off.
    risk_max_spread_mult: float = Field(3.0, ge=0, le=50)
    # Longest wait for the other broker's worker to finish reserving risk.
    risk_lock_timeout_ms: int = Field(5000, ge=100)

    # Dashboard / API login (Phase 8). Keep auth on; turning it off makes every request an
    # operator - only for tests.
    auth_enabled: bool = True
    secret_key: str | None = None        # signs sessions; generated into data/ if empty
    session_hours: int = Field(12, ge=1, le=168)

    # Execution (Phase 6)
    magic_number: int = 515001                 # marks this system's orders in MT5
    order_verify_attempts: int = Field(6, ge=1)
    order_verify_delay_s: float = Field(0.5, ge=0)
    # An order the broker shows no trace of (no position, order or deal) for this long, while
    # connected -> FAILED. A fill that still appears later is adopted.
    submitted_timeout_min: int = Field(3, ge=1)
    # Give up, before anything is sent, if this long passed since the price was checked.
    order_max_prepare_s: float = Field(10.0, gt=0, le=120)
    # An open trade whose position AND closing deal are both missing: alert after the first,
    # record it as closed for an unknown reason after the second. Its risk stays held until then.
    position_missing_alert_min: int = Field(5, ge=1)
    position_missing_close_min: int = Field(60, ge=5)

    # News (Phase 7). Provider: "csv" for now; a licensed feed adapter plugs in here.
    news_provider: str | None = None
    news_csv_path: str | None = None
    news_refresh_min: int = Field(15, ge=1)
    # With a provider configured, new entries are blocked if the calendar has not refreshed
    # successfully for this long (no data is not the same as no news).
    news_max_age_hours: float = Field(6, gt=0)

    news_blackout_before_min: int = Field(30, ge=0)
    news_blackout_after_min: int = Field(30, ge=0)

    rcg_mt5_terminal_path: str | None = None
    exness_mt5_terminal_path: str | None = None
    # Phase 2 connects to demo accounts only. A live (real-money) login is refused unless set.
    allow_live_account_connection: bool = False
    # Slow cycle: heartbeat, trade protection, symbol refresh (unchanged cadence).
    worker_heartbeat_s: int = Field(15, ge=5)
    # Full multi-timeframe catch-up; with fast sync on it is a recovery/maintenance pass.
    worker_history_refresh_s: int = Field(300, ge=30)
    # After connecting, the terminal may still show cut-off copies of the newest bars. For this
    # long bars are re-checked every slow cycle and nothing is analysed or decided. Heartbeat and
    # trade protection run as usual.
    worker_settle_s: int = Field(120, ge=0, le=900)
    # Fast market monitoring (redesign Phase 1): poll the latest tick of each symbol every
    # MARKET_POLL_S and store a bar as soon as a tick shows it has closed. false = the
    # previous behaviour (bars only on the WORKER_HISTORY_REFRESH_S catch-up).
    market_fast_sync: bool = True
    market_poll_s: float = Field(1.0, ge=0.2, le=60)
    # A tick older than this is reported as stale (monitoring only in this phase).
    market_max_tick_age_s: int = Field(60, ge=5)
    market_metrics_log_s: int = Field(300, ge=30)
    # Reuse frames and analyses of timeframes whose stored bars have not changed (redesign
    # Phase 2, app/analysis/cache.py). false = reload and re-analyse everything each time.
    analysis_cache: bool = True
    # Evaluate the strategy as soon as a completed M5 bar is stored and every timeframe due at
    # that moment has arrived (redesign Phase 3). Needs MARKET_FAST_SYNC. false = only on the
    # WORKER_HISTORY_REFRESH_S cycle. Entry rules are the same either way.
    strategy_on_bar_close: bool = True
    mt5_connect_timeout_ms: int = Field(60_000, ge=5_000)
    # The supervisor restarts a worker that has shown no activity for this long, for example
    # one stuck in a terminal call that never returns. 0 = off.
    worker_hang_s: int = Field(120, ge=0)
    # false: workers only attach to a terminal you have opened; true: they start it themselves.
    mt5_auto_launch: bool = False

    # Alerts (app/services/alerts.py): always logs/alerts.log; optionally a Windows desktop
    # notification and/or a JSON POST {"text": ...} to a webhook you control.
    alert_desktop: bool = False
    alert_webhook_url: str | None = None
    alert_check_s: int = Field(30, ge=5)

    def terminal_path(self, broker_code: str) -> str | None:
        return {"RCG": self.rcg_mt5_terminal_path,
                "EXNESS": self.exness_mt5_terminal_path}.get(broker_code.upper())

    @model_validator(mode="after")
    def _safety_checks(self) -> "Settings":
        if self.trading_mode is TradingMode.LIVE and not self.live_trading_allowed:
            raise ValueError("TRADING_MODE=live requires LIVE_TRADING_ALLOWED=true")
        if self.risk_per_trade_pct > self.max_combined_open_risk_pct:
            raise ValueError("RISK_PER_TRADE_PCT cannot exceed MAX_COMBINED_OPEN_RISK_PCT")
        if self.max_daily_loss_pct > self.max_drawdown_pct:
            raise ValueError("MAX_DAILY_LOSS_PCT cannot exceed MAX_DRAWDOWN_PCT")
        if self.market_poll_s > self.worker_heartbeat_s:
            raise ValueError("MARKET_POLL_S cannot exceed WORKER_HEARTBEAT_S")
        if self.worker_hang_s and self.worker_hang_s * 1000 < self.mt5_connect_timeout_ms + 30_000:
            raise ValueError("WORKER_HANG_S must exceed MT5_CONNECT_TIMEOUT_MS by at least 30 s")
        if self.position_missing_close_min <= self.position_missing_alert_min:
            raise ValueError("POSITION_MISSING_CLOSE_MIN must exceed POSITION_MISSING_ALERT_MIN")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
