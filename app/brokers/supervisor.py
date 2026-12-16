"""Runs one worker process per configured broker and restarts any that exit.

    python -m app.brokers.supervisor

Workers are separate OS processes, so a crash, hang or terminal fault in one broker cannot
affect the other. A worker that shows no activity for WORKER_HANG_S (liveness.py) is stopped and
started again. Restarts back off (5s -> 10s -> ... -> 5 min) and reset after a worker has
stayed up for 10 minutes.
"""

import contextlib
import logging
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)

MIN_BACKOFF_S, MAX_BACKOFF_S, HEALTHY_AFTER_S = 5.0, 300.0, 600.0


@dataclass
class _Child:
    name: str
    cmd: list[str]
    proc: subprocess.Popen | None = None
    started_at: float = 0.0
    restart_at: float = 0.0
    backoff: float = MIN_BACKOFF_S
    restarts: int = 0
    exits: list[int] = field(default_factory=list)
    liveness: Path | None = None      # file the worker keeps changing
    seen: str | None = None
    idle_s: float = 0.0               # how long it has not changed
    hangs: int = 0


class Supervisor:
    def __init__(self, commands: dict[str, list[str]], clock: Callable[[], float] = time.monotonic,
                 min_backoff: float = MIN_BACKOFF_S, max_backoff: float = MAX_BACKOFF_S,
                 on_exit: Callable[[str, int], None] | None = None,
                 on_tick: Callable[[], None] | None = None, tick_every: float = 30.0,
                 liveness: dict[str, Path] | None = None, hang_after_s: float = 0.0,
                 on_hang: Callable[[str, float], None] | None = None):
        self.children = {n: _Child(n, c, backoff=min_backoff) for n, c in commands.items()}
        self.clock = clock
        self.min_backoff, self.max_backoff = min_backoff, max_backoff
        self.on_exit, self.on_tick, self.tick_every = on_exit, on_tick, tick_every
        self._next_tick = 0.0
        self.hang_after_s, self.on_hang = hang_after_s, on_hang
        self._last_poll: float | None = None
        for name, path in (liveness or {}).items():
            if name in self.children:
                self.children[name].liveness = path

    def start(self) -> None:
        for child in self.children.values():
            self._spawn(child)

    def _spawn(self, child: _Child) -> None:
        log.info("starting %s: %s", child.name, " ".join(child.cmd))
        child.proc = subprocess.Popen(child.cmd)
        child.started_at = self.clock()
        child.seen, child.idle_s = None, 0.0

    def _check_hang(self, child: _Child, step: float) -> None:
        """Kill a worker whose liveness file has stopped changing. Time is added up between
        polls and each step is capped, so a PC that slept does not count as a hang."""
        if not self.hang_after_s or child.liveness is None:
            return
        try:
            seen = child.liveness.read_text()
        except OSError:
            seen = None
        if seen != child.seen:
            child.seen, child.idle_s = seen, 0.0
            return
        child.idle_s += min(step, 5.0)
        if child.idle_s < self.hang_after_s:
            return
        log.error("%s shows no activity for %.0f s; stopping it", child.name, child.idle_s)
        child.hangs += 1
        idle, child.idle_s = child.idle_s, 0.0
        child.proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            child.proc.wait(10)
        child.backoff = self.min_backoff        # back as soon as possible: trades need watching
        if self.on_hang:
            try:
                self.on_hang(child.name, idle)
            except Exception:
                log.exception("hang callback failed")

    def poll(self) -> None:
        """Check each child once; restart exited ones when their backoff has elapsed."""
        now = self.clock()
        step, self._last_poll = now - (self._last_poll or now), now
        for child in self.children.values():
            if child.proc is not None:
                if child.proc.poll() is None:
                    self._check_hang(child, step)
                code = child.proc.poll()
                if code is None:
                    if now - child.started_at >= HEALTHY_AFTER_S:
                        child.backoff = self.min_backoff
                    continue
                child.exits.append(code)
                log.error("%s exited with code %s; restarting in %.0fs", child.name, code,
                          child.backoff)
                child.proc = None
                if self.on_exit:
                    try:
                        self.on_exit(child.name, code)
                    except Exception:
                        log.exception("exit callback failed")
                child.restart_at = now + child.backoff
                child.backoff = min(child.backoff * 2, self.max_backoff)
            elif now >= child.restart_at:
                child.restarts += 1
                self._spawn(child)
        if self.on_tick and now >= self._next_tick:
            self._next_tick = now + self.tick_every
            try:
                self.on_tick()
            except Exception:       # alerting must never take the supervisor down
                log.exception("supervisor tick failed")

    def stop(self, timeout: float = 15.0) -> None:
        for child in self.children.values():
            if child.proc and child.proc.poll() is None:
                child.proc.terminate()
        for child in self.children.values():
            if child.proc:
                try:
                    child.proc.wait(timeout)
                except subprocess.TimeoutExpired:
                    child.proc.kill()

    def run(self, interval: float = 1.0) -> None:
        self.start()
        try:
            while True:
                time.sleep(interval)
                self.poll()
        except KeyboardInterrupt:
            log.info("stopping workers")
        finally:
            self.stop()


def worker_commands() -> dict[str, list[str]]:
    from app.core.config import get_settings

    settings = get_settings()
    cmds = {}
    for broker in ("RCG", "EXNESS"):
        path = settings.terminal_path(broker)
        if not path:
            log.warning("%s: no terminal path configured; skipped", broker)
            continue
        if not Path(path).is_file():
            log.warning("%s: terminal not found at %s; skipped", broker, path)
            continue
        cmds[broker] = [sys.executable, "-m", "app.brokers.worker", "--broker", broker]
    if settings.news_provider:
        cmds["NEWS"] = [sys.executable, "-m", "app.news.worker"]
    return cmds


def main() -> int:
    from app.brokers.liveness import liveness_path
    from app.core.config import get_settings
    from app.core.logging import configure_logging

    s = get_settings()
    configure_logging(s.log_level, s.log_dir, filename="supervisor.log")
    from app.ops.move import retired
    if why := retired():
        log.error(why)
        return 3
    cmds = worker_commands()
    if not cmds:
        log.error("no MT5 terminals configured/found; set *_MT5_TERMINAL_PATH in .env")
        return 2
    from app.db.session import SessionLocal
    from app.services.alerts import AlertMonitor, Notifier

    alerts = AlertMonitor(Notifier(s), SessionLocal)
    Supervisor(cmds, on_exit=alerts.worker_exited, on_tick=alerts.tick,
               tick_every=s.alert_check_s, hang_after_s=s.worker_hang_s,
               liveness={b: liveness_path(b) for b in ("RCG", "EXNESS")},
               on_hang=alerts.worker_hung).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
