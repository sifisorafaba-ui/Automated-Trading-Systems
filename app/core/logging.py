"""Console + rotating file logging. Trading decisions are also written to audit_events in the DB.

Each process gets its own log file (Windows cannot rotate a file another process holds open).
"""

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

_FORMAT = "%(asctime)s %(levelname)-8s %(name)s | %(message)s"


def configure_logging(level: str = "INFO", log_dir: str = "logs",
                      filename: str = "app.log") -> None:
    root = logging.getLogger()
    if getattr(root, "_ats_configured", False):
        return
    root.setLevel(level.upper())
    formatter = logging.Formatter(_FORMAT)

    console = logging.StreamHandler()
    console.setFormatter(formatter)
    root.addHandler(console)

    Path(log_dir).mkdir(parents=True, exist_ok=True)
    file_handler = RotatingFileHandler(
        Path(log_dir) / filename, maxBytes=10_000_000, backupCount=10, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    root.addHandler(file_handler)
    root._ats_configured = True  # type: ignore[attr-defined]
