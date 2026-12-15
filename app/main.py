from pathlib import Path

from fastapi import Depends, FastAPI
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from app.api.accounts import router as accounts_router
from app.api.auth import current_user
from app.api.auth import router as auth_router
from app.api.dashboard import router as dashboard_router
from app.api.market import router as market_router
from app.api.news import router as news_router
from app.api.risk import router as risk_router
from app.api.routes import public as public_router
from app.api.routes import router as controls_router
from app.api.signals import router as signals_router
from app.api.strategies import router as strategies_router
from app.api.validation import router as validation_router
from app.core.config import get_settings
from app.core.logging import configure_logging

settings = get_settings()
configure_logging(settings.log_level, settings.log_dir)

app = FastAPI(
    title=settings.app_name,
    version="0.8.0",
    description="Automated trading system API (demo). Log in at /auth/login; the dashboard "
                "is at /dashboard/.",
)

# Public: health and login. Everything else needs a logged-in user; changes need 'operator'.
app.include_router(public_router)
app.include_router(auth_router)
LOGGED_IN = [Depends(current_user)]
for r in (controls_router, accounts_router, market_router, signals_router, risk_router,
          news_router, dashboard_router, validation_router, strategies_router):
    app.include_router(r, dependencies=LOGGED_IN)

# The built React dashboard (dashboard/dist), served from the same address as the API.
DIST = Path(__file__).resolve().parents[1] / "dashboard" / "dist"
if DIST.is_dir():
    app.mount("/dashboard", StaticFiles(directory=DIST, html=True), name="dashboard")


@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse("/dashboard/" if DIST.is_dir() else "/docs")
