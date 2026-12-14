"""Phase 10 validation: readiness checklist and the demo forward test (read only)."""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.models import TradingAccount
from app.validation import forward, readiness

router = APIRouter(prefix="/validation", tags=["validation"])


@router.get("/readiness")
def get_readiness(db: Session = Depends(get_db)):
    return readiness.evaluate(db)


@router.get("/forward/{account_id}")
def get_forward(account_id: int, db: Session = Depends(get_db)):
    """Live figures from the database; parity comes from the latest saved forward report
    (the replay takes minutes, so it runs from the command line, not per request)."""
    if db.get(TradingAccount, account_id) is None:
        raise HTTPException(404, "account not found")
    rep = forward.report(db, account_id, with_parity=False)
    rep.pop("by_instrument", None)
    saved = readiness.latest_report("forward", account_id, readiness.ROOT / "reports")
    if saved:
        path, data = saved
        rep["parity"] = data.get("parity")
        rep["parity_report"] = path.name
    return rep
