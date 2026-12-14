"""Calendar refresh loop, run by the supervisor when NEWS_PROVIDER is set.

    python -m app.news.worker

One process for both brokers (the calendar is not broker-specific). Failures are audited and
retried on the next cycle; the risk engine blocks entries if the calendar goes stale.
"""

import logging
import sys
import threading

from app.domain import AuditCategory, Severity
from app.news.service import provider_from_settings, refresh
from app.services.reporting import audit

log = logging.getLogger(__name__)


def run_forever(settings, session_factory, stop: threading.Event) -> None:
    provider = provider_from_settings(settings)
    if provider is None:
        log.error("NEWS_PROVIDER is not set")
        return
    log.info("news worker: %s every %s min", provider.name, settings.news_refresh_min)
    while not stop.is_set():
        with session_factory() as db:
            try:
                counts = refresh(db, provider)
                log.info("calendar refreshed: %s", counts)
            except Exception as exc:
                db.rollback()
                log.exception("calendar refresh failed")
                audit(db, AuditCategory.NEWS, f"news:{provider.name}", "calendar_refresh_failed",
                      f"{type(exc).__name__}: {exc}", Severity.ERROR)
                db.commit()
        stop.wait(settings.news_refresh_min * 60)


def main() -> int:
    from app.core.config import get_settings
    from app.core.logging import configure_logging
    from app.db.session import SessionLocal

    s = get_settings()
    configure_logging(s.log_level, s.log_dir, filename="news.log")
    stop = threading.Event()
    try:
        run_forever(s, SessionLocal, stop)
    except KeyboardInterrupt:
        stop.set()
    return 0


if __name__ == "__main__":
    sys.exit(main())
