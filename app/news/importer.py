"""Import an economic-calendar CSV once (format: app/news/providers/csv_file.py).

    python -m app.news.importer path\\to\\calendar.csv
"""

import sys

from app.news.providers.csv_file import CsvFormatError, parse
from app.news.service import upsert


def main(argv=None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if len(args) != 1:
        print(__doc__)
        return 2
    try:
        events = parse(args[0])
    except (OSError, CsvFormatError) as exc:
        print(f"Cannot import: {exc}")
        return 2
    from app.db.session import SessionLocal
    from app.domain import AuditCategory
    from app.services.reporting import audit

    with SessionLocal() as db:
        counts = upsert(db, "csv", events)
        audit(db, AuditCategory.NEWS, "news:import", "calendar_imported",
              f"{len(events)} events from {args[0]}: {counts}", actor="cli", **counts)
        db.commit()
    high = sum(1 for e in events if str(e.impact).lower() in ("high", "3", "***"))
    print(f"{len(events)} events ({high} high impact): {counts}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
