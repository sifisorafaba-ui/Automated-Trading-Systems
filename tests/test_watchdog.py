"""A worker stuck in a terminal call is noticed from outside and restarted."""

import sys
import threading
import time
from types import SimpleNamespace

import psutil
import pytest

from app.brokers.liveness import Liveness
from app.brokers.supervisor import Supervisor
from app.core.config import Settings
from app.services.alerts import AlertMonitor, Notifier
from tests.fake_mt5 import FakeMT5

HANGS = ("import sys, time, pathlib\np = pathlib.Path(sys.argv[1])\n"
         "for i in range(5):\n    p.write_text(str(i)); time.sleep(0.1)\ntime.sleep(60)")
WORKS = ("import sys, time, pathlib\np = pathlib.Path(sys.argv[1])\n"
         "for i in range(600):\n    p.write_text(str(i)); time.sleep(0.1)")


def test_frozen_worker_is_killed_and_restarted_and_the_other_is_left_alone(tmp_path):
    files = {"stuck": tmp_path / "a", "fine": tmp_path / "b"}
    hung = []
    sup = Supervisor({"stuck": [sys.executable, "-c", HANGS, str(files["stuck"])],
                      "fine": [sys.executable, "-c", WORKS, str(files["fine"])]},
                     min_backoff=0.2, liveness=files, hang_after_s=2.0,
                     on_hang=lambda n, s: hung.append((n, s)))
    sup.start()
    stuck, fine = sup.children["stuck"], sup.children["fine"]
    first, fine_pid = psutil.Process(stuck.proc.pid), fine.proc.pid
    try:
        time.sleep(0.5)
        family = [first, *first.children(recursive=True)]
        deadline = time.monotonic() + 20
        while not stuck.restarts and time.monotonic() < deadline:
            time.sleep(0.1)
            sup.poll()
        assert stuck.restarts == 1 and [n for n, _ in hung] == ["stuck"]
        # the whole process tree is gone (a venv's python.exe starts a second process)
        assert psutil.wait_procs(family, timeout=5)[1] == []
        assert fine.hangs == 0 and fine.proc.pid == fine_pid and fine.proc.poll() is None
    finally:
        sup.stop(5)


def _sup(tmp_path, clock, hang_after=120.0):
    f = tmp_path / "w"
    s = Supervisor({"w": ["x"]}, clock=lambda: clock[0], liveness={"w": f},
                   hang_after_s=hang_after)
    killed = []
    s.children["w"].proc = SimpleNamespace(poll=lambda: 1 if killed else None,
                                           kill=lambda: killed.append(1), wait=lambda t: 0)
    return s, f, killed


def test_a_pc_that_slept_is_not_a_hang(tmp_path):
    clock = [1000.0]
    s, f, killed = _sup(tmp_path, clock)
    f.write_text("1")
    s.poll()
    clock[0] += 8 * 3600
    s.poll()
    assert not killed and s.children["w"].idle_s <= 5


def test_worker_that_never_started_beating_is_restarted_too(tmp_path):
    clock = [0.0]
    s, _, killed = _sup(tmp_path, clock)
    for _ in range(119):
        clock[0] += 1
        s.poll()
    assert not killed
    for _ in range(3):
        clock[0] += 1
        s.poll()
    assert killed


def test_every_terminal_call_counts_as_activity(tmp_path):
    clock = [0.0]
    live = Liveness(tmp_path / "x", clock=lambda: clock[0])
    fake = FakeMT5()
    mt5 = live.wrap(fake)
    assert mt5.TIMEFRAME_M5 == 5                           # constants pass through
    assert mt5.initialize("p") and mt5.symbols_get()
    before = (tmp_path / "x").read_text()
    clock[0] += 2
    mt5.terminal_info()
    assert (tmp_path / "x").read_text() != before


def test_long_retry_waits_keep_beating(db):
    """A blocked worker waits 5 minutes between attempts: that is not a hang."""
    from app.domain import BrokerCode, ConnectionStatus
    from tests.test_worker import exness, make_worker
    w = make_worker(BrokerCode.EXNESS, exness())
    beats, waits, stop = [], [], threading.Event()
    w.beat = lambda: beats.append(1)
    w.tick = lambda: ConnectionStatus.BLOCKED

    class Stop:
        def is_set(self):
            return stop.is_set()

        def wait(self, s):
            waits.append(s)
            if sum(waits) >= 300:
                stop.set()
    w.run_forever(Stop())
    assert max(waits) <= 5 and len(beats) >= 60


def test_time_limit_must_allow_for_a_slow_connection():
    with pytest.raises(ValueError, match="WORKER_HANG_S"):
        Settings(_env_file=None, worker_hang_s=60, mt5_connect_timeout_ms=60_000)
    assert Settings(_env_file=None, worker_hang_s=0).worker_hang_s == 0


def test_operator_is_told(tmp_path):
    n = Notifier(Settings(_env_file=None, log_dir=str(tmp_path)))
    a = AlertMonitor(n, None, state_path=tmp_path / "s.json")
    a.worker_hung("RCG", 121)
    a.worker_hung("RCG", 121)
    text = (tmp_path / "alerts.log").read_text()
    assert text.count("RCG worker was frozen") == 1 and "stay in place" in text
