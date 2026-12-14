"""Broker accounts, connection health and symbol mappings."""

from datetime import datetime
from decimal import Decimal

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.domain import (
    AccountMode,
    AuditCategory,
    CanonicalInstrument,
    ConnectionStatus,
    MappingSource,
)
from app.models import Broker, BrokerSymbol, Instrument, TradingAccount
from app.services.reporting import audit

router = APIRouter(prefix="/accounts", tags=["accounts"])


class AccountOut(BaseModel):
    id: int
    broker: str
    label: str
    login: int
    server: str
    company: str | None
    currency: str
    mode: AccountMode
    connection_status: ConnectionStatus
    last_heartbeat_at: datetime | None
    last_error: str | None
    balance: Decimal | None
    equity: Decimal | None
    leverage: int | None
    server_utc_offset_min: int | None
    trading_enabled: bool


class SymbolOut(BaseModel):
    instrument: CanonicalInstrument
    symbol: str
    mapping_source: MappingSource
    description: str | None
    trade_mode: int | None
    digits: int | None
    contract_size: Decimal | None
    tick_size: Decimal | None
    tick_value: Decimal | None
    volume_min: Decimal | None
    volume_max: Decimal | None
    volume_step: Decimal | None
    stops_level_points: int | None
    profit_currency: str | None
    spec_updated_at: datetime | None
    trading_enabled: bool


class SymbolIn(BaseModel):
    symbol: str = Field(min_length=1, max_length=50, pattern=r"^[A-Za-z0-9._#\-+]+$")


def _actor(x_operator: str | None = Header(default=None)) -> str:
    return x_operator or "local-operator"


def _account(db: Session, account_id: int) -> TradingAccount:
    acc = db.get(TradingAccount, account_id)
    if acc is None:
        raise HTTPException(404, "account not found")
    return acc


def _instrument(db: Session, code: CanonicalInstrument) -> Instrument:
    inst = db.scalar(select(Instrument).where(Instrument.code == code))
    if inst is None:
        raise HTTPException(404, "instrument not found")
    return inst


def _symbol_out(m: BrokerSymbol) -> SymbolOut:
    return SymbolOut(instrument=m.instrument.code, **{
        k: getattr(m, k) for k in SymbolOut.model_fields if k != "instrument"})


@router.get("", response_model=list[AccountOut])
def list_accounts(db: Session = Depends(get_db)):
    rows = db.execute(select(TradingAccount, Broker.code).join(Broker)
                      .order_by(TradingAccount.id)).all()
    return [
        AccountOut(id=a.id, broker=code.value, label=a.label, login=a.login, server=a.server,
                   company=a.company, currency=a.currency, mode=a.mode,
                   connection_status=a.connection_status, last_heartbeat_at=a.last_heartbeat_at,
                   last_error=a.last_error, balance=a.last_balance, equity=a.last_equity,
                   leverage=a.leverage, server_utc_offset_min=a.server_utc_offset_min,
                   trading_enabled=a.trading_enabled)
        for a, code in rows
    ]


@router.get("/{account_id}/symbols", response_model=list[SymbolOut])
def list_symbols(account_id: int, db: Session = Depends(get_db)):
    _account(db, account_id)
    rows = db.scalars(select(BrokerSymbol).where(BrokerSymbol.account_id == account_id)
                      .order_by(BrokerSymbol.instrument_id)).all()
    return [_symbol_out(m) for m in rows]


@router.put("/{account_id}/symbols/{instrument}", response_model=SymbolOut)
def set_symbol(account_id: int, instrument: CanonicalInstrument, body: SymbolIn,
               db: Session = Depends(get_db), actor: str = Depends(_actor)):
    """Pin the broker symbol for an instrument. The worker validates it against the terminal
    on its next cycle and fills in the contract specification."""
    _account(db, account_id)
    inst = _instrument(db, instrument)
    clash = db.scalar(select(BrokerSymbol).where(
        BrokerSymbol.account_id == account_id, BrokerSymbol.symbol == body.symbol,
        BrokerSymbol.instrument_id != inst.id))
    if clash is not None:
        raise HTTPException(409, f"{body.symbol} is already mapped to another instrument")
    m = db.scalar(select(BrokerSymbol).where(BrokerSymbol.account_id == account_id,
                                             BrokerSymbol.instrument_id == inst.id))
    old = m.symbol if m else None
    if m is None:
        m = BrokerSymbol(account_id=account_id, instrument_id=inst.id, symbol=body.symbol,
                         trading_enabled=False)
        db.add(m)
    m.symbol = body.symbol
    m.mapping_source = MappingSource.MANUAL
    if old != body.symbol:
        m.spec_updated_at = None  # spec belongs to the old symbol; worker refreshes it
    audit(db, AuditCategory.CONTROL, "api", "symbol_set_manual",
          f"{instrument.value} -> {body.symbol} (was {old})", actor=actor, account_id=account_id)
    db.commit()
    db.refresh(m)
    return _symbol_out(m)


@router.delete("/{account_id}/symbols/{instrument}", status_code=204)
def clear_manual_symbol(account_id: int, instrument: CanonicalInstrument,
                        db: Session = Depends(get_db), actor: str = Depends(_actor)):
    """Return an instrument to automatic discovery on the worker's next cycle."""
    _account(db, account_id)
    inst = _instrument(db, instrument)
    m = db.scalar(select(BrokerSymbol).where(BrokerSymbol.account_id == account_id,
                                             BrokerSymbol.instrument_id == inst.id))
    if m is None:
        raise HTTPException(404, "no mapping for this instrument")
    m.mapping_source = MappingSource.DISCOVERED
    m.spec_updated_at = None
    audit(db, AuditCategory.CONTROL, "api", "symbol_set_auto",
          f"{instrument.value} returned to discovery (was {m.symbol})", actor=actor,
          account_id=account_id)
    db.commit()


class EnabledIn(BaseModel):
    enabled: bool


@router.put("/{account_id}/trading")
def set_account_trading(account_id: int, body: EnabledIn, db: Session = Depends(get_db),
                        actor: str = Depends(_actor)):
    """Per-broker switch. Automated trading also needs the global controls and .env key."""
    acc = _account(db, account_id)
    if body.enabled and not acc.is_active:
        raise HTTPException(409, "account is retired (another login replaced it)")
    acc.trading_enabled = body.enabled
    audit(db, AuditCategory.CONTROL, "api", "account_trading_" + ("on" if body.enabled else "off"),
          f"Trading {'enabled' if body.enabled else 'disabled'} for account {acc.login}",
          actor=actor, account_id=acc.id)
    db.commit()
    return {"account_id": acc.id, "trading_enabled": acc.trading_enabled}


@router.put("/{account_id}/symbols/{instrument}/trading")
def set_symbol_trading(account_id: int, instrument: CanonicalInstrument, body: EnabledIn,
                       db: Session = Depends(get_db), actor: str = Depends(_actor)):
    """Per-instrument switch on one account."""
    _account(db, account_id)
    inst = _instrument(db, instrument)
    m = db.scalar(select(BrokerSymbol).where(BrokerSymbol.account_id == account_id,
                                             BrokerSymbol.instrument_id == inst.id))
    if m is None:
        raise HTTPException(404, "no mapping for this instrument")
    m.trading_enabled = body.enabled
    audit(db, AuditCategory.CONTROL, "api", "symbol_trading_" + ("on" if body.enabled else "off"),
          f"Trading {'enabled' if body.enabled else 'disabled'} for {m.symbol}",
          actor=actor, account_id=account_id)
    db.commit()
    return {"account_id": account_id, "instrument": instrument.value, "symbol": m.symbol,
            "trading_enabled": m.trading_enabled}
