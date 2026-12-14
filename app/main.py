from fastapi import FastAPI

from app.api.accounts import router as accounts_router
from app.api.market import router as market_router
from app.api.risk import router as risk_router
from app.api.routes import router
from app.api.signals import router as signals_router
from app.core.config import get_settings
from app.core.logging import configure_logging

settings = get_settings()
configure_logging(settings.log_level, settings.log_dir)

app = FastAPI(
    title=settings.app_name,
    version="0.1.0",
    description="Phase 5: signals with risk checks and sizing. Order placement is not possible.",
)
app.include_router(router)
app.include_router(accounts_router)
app.include_router(market_router)
app.include_router(signals_router)
app.include_router(risk_router)
