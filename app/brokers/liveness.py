"""Is a worker still doing something?

A call into an MT5 terminal can block for minutes, and while it does the worker can neither
protect trades nor notice by itself. So every worker touches a small file around each terminal
call and each loop, and the supervisor, a separate process, restarts a worker whose file stops
changing (WORKER_HANG_S). An order that was being sent at that moment is safe: it was saved as
SUBMITTED first, and the trade monitor finds out what happened to it.
"""

import contextlib
import time
from pathlib import Path

LIVENESS_DIR = Path("data") / "liveness"


def liveness_path(name: str) -> Path:
    return LIVENESS_DIR / f"{name}.txt"


class Liveness:
    def __init__(self, path: Path, every_s: float = 1.0, clock=time.monotonic):
        self.path, self.every_s, self.clock = path, every_s, clock
        self._last = -1e9
        self.n = 0

    def beat(self) -> None:
        now = self.clock()
        if now - self._last < self.every_s:
            return
        self._last = now
        self.n += 1
        with contextlib.suppress(OSError):       # a full disk must not stop trade protection
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(str(self.n))

    def wrap(self, mt5):
        return _Watched(mt5, self.beat)


class _Watched:
    """The MetaTrader5 module, with a beat before and after every call."""

    def __init__(self, mt5, beat):
        self._mt5, self._beat = mt5, beat

    def __getattr__(self, name):
        attr = getattr(self._mt5, name)
        if not callable(attr):
            return attr

        def call(*args, **kwargs):
            self._beat()
            try:
                return attr(*args, **kwargs)
            finally:
                self._beat()
        return call
