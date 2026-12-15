"""Alerts: tell the operator about critical conditions without relying on the dashboard.

Runs inside the supervisor (one process, so nothing is sent twice) every ALERT_CHECK_S:

* every new CRITICAL audit event (unprotected position, emergency close or stop, failed
  monitor, live-account block, ...), de-duplicated per action/account for 30 minutes;
* a worker process that exits or freezes (reported by the supervisor itself);
* a broker heartbeat older than 5 minutes while markets are open, and its recovery;
* the database being unreachable, and its recovery.

Channels: logs/alerts.log always; a Windows desktop notification when ALERT_DESKTOP=true;
an HTTP POST of {"text": ...} to ALERT_WEBHOOK_URL when set (Slack/Teams/ntfy/Discord-style
endpoints accept this). Sending never raises: a failed channel is logged and the rest continue.
"""

import json
import logging
import os
import subprocess
import sys
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from app.core.config import Settings

log = logging.getLogger(__name__)

DEDUPE = timedelta(minutes=30)
HEARTBEAT_STALE = timedelta(minutes=5)
STARTUP_GRACE = timedelta(minutes=5)     # workers need a moment to connect after a (re)start

_TOAST = (
    "Add-Type -AssemblyName System.Windows.Forms; Add-Type -AssemblyName System.Drawing;"
    "$n = New-Object System.Windows.Forms.NotifyIcon;"
    "$n.Icon = [System.Drawing.SystemIcons]::Warning; $n.Visible = $true;"
    "$n.ShowBalloonTip(15000, $env:ATS_ALERT_TITLE, $env:ATS_ALERT_TEXT, 'Warning');"
    "Start-Sleep -Seconds 16; $n.Dispose()"
)


def markets_open(now: datetime) -> bool:
    """Gold and US index CFDs trade Sunday ~22:00 UTC to Friday ~21:00 UTC (approximate)."""
    wd, h = now.weekday(), now.hour
    if wd == 5:
        return False
    if wd == 6:
        return h >= 23
    if wd == 4:
        return h < 20
    return True


class Notifier:
    def __init__(self, settings: Settings, post=urllib.request.urlopen, spawn=subprocess.Popen):
        self.s, self._post, self._spawn = settings, post, spawn
        self.path = Path(settings.log_dir) / "alerts.log"

    def send(self, title: str, text: str, now: datetime | None = None) -> None:
        now = now or datetime.now(UTC)
        line = f"{now:%Y-%m-%d %H:%M:%S} UTC  {title}: {text}"
        log.warning("ALERT %s: %s", title, text)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            log.exception("could not write %s", self.path)
        if self.s.alert_desktop and sys.platform == "win32":
            try:   # title/text go through the environment, never into the command line
                env = {**os.environ, "ATS_ALERT_TITLE": title[:60], "ATS_ALERT_TEXT": text[:240]}
                self._spawn(["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command",
                             _TOAST], env=env, creationflags=getattr(subprocess,
                                                                     "CREATE_NO_WINDOW", 0))
            except Exception:
                log.exception("desktop alert failed")
        if self.s.alert_webhook_url:
            try:
                body = json.dumps({"text": f"[Trading] {title}: {text}"}).encode()
                req = urllib.request.Request(self.s.alert_webhook_url, data=body, method="POST",
                                             headers={"Content-Type": "application/json"})
                self._post(req, timeout=5).close()
            except Exception:
                log.exception("webhook alert failed")


@dataclass
class AlertMonitor:
    notifier: Notifier
    session_factory: Callable
    state_path: Path = Path("data/alerts_state.json")
    last_id: int | None = None
    sent: dict[str, datetime] = field(default_factory=dict)
    stale: set[int] = field(default_factory=set)
    db_down: bool = False
    started_at: datetime | None = None

    def _load(self) -> None:
        if self.last_id is None and self.state_path.exists():
            try:
                self.last_id = json.loads(self.state_path.read_text())["last_id"]
            except (ValueError, KeyError, OSError):
                self.last_id = None

    def _save(self) -> None:
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            self.state_path.write_text(json.dumps({"last_id": self.last_id}))
        except OSError:
            log.exception("could not save alert state")

    def _once(self, key: str, now: datetime) -> bool:
        last = self.sent.get(key)
        if last and now - last < DEDUPE:
            return False
        self.sent[key] = now
        return True

    def worker_exited(self, name: str, code: int, now: datetime | None = None) -> None:
        now = now or datetime.now(UTC)
        if self._once(f"exit:{name}", now):
            self.notifier.send(f"{name} worker stopped",
                               f"exit code {code}; the supervisor is restarting it", now)

    def worker_hung(self, name: str, idle_s: float, now: datetime | None = None) -> None:
        now = now or datetime.now(UTC)
        if self._once(f"hang:{name}", now):
            self.notifier.send(f"{name} worker was frozen",
                               f"no activity for {idle_s:.0f} s (is the MT5 terminal responding?); "
                               f"restarted. Stops already at the broker stay in place", now)

    def tick(self, now: datetime | None = None) -> None:
        from sqlalchemy import func, select

        from app.domain import Severity
        from app.models import AccountSnapshot, AuditEvent, TradingAccount

        now = now or datetime.now(UTC)
        self.started_at = self.started_at or now
        self._load()
        try:
            with self.session_factory() as db:
                if self.last_id is None:          # first run: start from now, no backlog flood
                    self.last_id = db.scalar(select(func.max(AuditEvent.id))) or 0
                    self._save()
                events = db.scalars(select(AuditEvent).where(
                    AuditEvent.id > self.last_id, AuditEvent.severity == Severity.CRITICAL)
                    .order_by(AuditEvent.id)).all()
                newest = db.scalar(select(func.max(AuditEvent.id))) or self.last_id
                accounts = db.execute(select(TradingAccount.id, TradingAccount.login,
                                             func.max(AccountSnapshot.taken_at))
                                      .outerjoin(AccountSnapshot,
                                                 AccountSnapshot.account_id == TradingAccount.id)
                                      .where(TradingAccount.is_active.is_(True))
                                      .group_by(TradingAccount.id, TradingAccount.login)).all()
        except Exception as exc:
            if not self.db_down:
                self.db_down = True
                self.notifier.send("Database unreachable",
                                   f"{type(exc).__name__}: workers cannot record or trade", now)
            return
        if self.db_down:
            self.db_down = False
            self.notifier.send("Database back", "connection restored", now)
        for e in events:
            if self._once(f"{e.action}:{e.account_id}", now):
                self.notifier.send(f"CRITICAL {e.action}", e.message, now)
        self.last_id = max(self.last_id, newest)
        self._save()
        if not markets_open(now) or now - self.started_at < STARTUP_GRACE:
            return
        for acc_id, login, last in accounts:
            last = last.replace(tzinfo=last.tzinfo or UTC) if last else None
            if last is None or now - last > HEARTBEAT_STALE:
                if acc_id not in self.stale:
                    self.stale.add(acc_id)
                    self.notifier.send(f"Account {login} silent",
                                       f"no heartbeat since {last or 'ever'}: terminal closed, "
                                       "Algo Trading off, or worker down", now)
            elif acc_id in self.stale:
                self.stale.discard(acc_id)
                self.notifier.send(f"Account {login} back", "heartbeat restored", now)
