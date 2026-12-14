"""Login, sessions and role checks.

* POST /auth/login sets an HttpOnly, SameSite=Strict session cookie (the dashboard) and also
  returns the token (scripts send it as "Authorization: Bearer <token>").
* Every API route except /health and /auth/login needs a logged-in user; any route that
  changes something needs the 'operator' role. The user is re-read from the database on each
  request, so disabling a user or changing a role takes effect immediately.
* 5 failed logins for a username within 5 minutes -> locked for 5 minutes.
"""

import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.security import make_token, read_token, secret_key, verify_password
from app.core.config import Settings, get_settings
from app.db.session import get_db
from app.domain import AuditCategory, Severity
from app.models import User
from app.services.reporting import audit

COOKIE = "ats_session"
MAX_FAILURES, WINDOW_S = 5, 300
_failures: dict[str, list[float]] = defaultdict(list)

router = APIRouter(prefix="/auth", tags=["auth"])


@dataclass(frozen=True)
class CurrentUser:
    username: str
    role: str

    @property
    def is_operator(self) -> bool:
        return self.role == "operator"


def _key(settings: Settings) -> bytes:
    return secret_key(settings.secret_key)


def current_user(request: Request, settings: Settings = Depends(get_settings),
                 db: Session = Depends(get_db),
                 x_operator: str | None = Header(default=None)) -> CurrentUser:
    if not settings.auth_enabled:
        return CurrentUser(x_operator or "local-operator", "operator")
    token = request.cookies.get(COOKIE)
    auth = request.headers.get("authorization", "")
    if not token and auth.lower().startswith("bearer "):
        token = auth[7:].strip()
    claims = read_token(_key(settings), token) if token else None
    if claims is None:
        raise HTTPException(401, "not logged in", headers={"WWW-Authenticate": "Bearer"})
    user = db.scalar(select(User).where(User.username == claims["sub"]))
    if user is None or not user.is_active:
        raise HTTPException(401, "user is disabled")
    return CurrentUser(user.username, user.role)


def require_operator(user: CurrentUser = Depends(current_user)) -> CurrentUser:
    if not user.is_operator:
        raise HTTPException(403, "operator role required")
    return user


def operator_actor(user: CurrentUser = Depends(require_operator)) -> str:
    """For endpoints that change state: enforces the operator role, returns the audit actor."""
    return user.username


class LoginIn(BaseModel):
    username: str
    password: str


@router.post("/login")
def login(body: LoginIn, response: Response, settings: Settings = Depends(get_settings),
          db: Session = Depends(get_db)):
    now = time.time()
    recent = [t for t in _failures[body.username] if now - t < WINDOW_S]
    _failures[body.username] = recent
    if len(recent) >= MAX_FAILURES:
        raise HTTPException(429, "too many failed logins; wait 5 minutes")
    user = db.scalar(select(User).where(User.username == body.username))
    if user is None or not user.is_active or not verify_password(body.password,
                                                                  user.password_hash):
        _failures[body.username].append(now)
        audit(db, AuditCategory.CONTROL, "auth", "login_failed",
              f"Failed login for '{body.username[:50]}'", Severity.WARNING)
        db.commit()
        raise HTTPException(401, "wrong username or password")
    _failures.pop(body.username, None)
    token = make_token(_key(settings), user.username, user.role, settings.session_hours)
    response.set_cookie(COOKIE, token, max_age=settings.session_hours * 3600, httponly=True,
                        samesite="strict", secure=False, path="/")
    user.last_login_at = datetime.now(UTC)
    audit(db, AuditCategory.CONTROL, "auth", "login", f"{user.username} logged in",
          actor=user.username)
    db.commit()
    return {"username": user.username, "role": user.role, "token": token,
            "expires_in_s": settings.session_hours * 3600}


@router.post("/logout")
def logout(response: Response):
    response.delete_cookie(COOKIE, path="/")
    return {"ok": True}


@router.get("/me")
def me(user: CurrentUser = Depends(current_user), settings: Settings = Depends(get_settings)):
    return {"username": user.username, "role": user.role, "auth_enabled": settings.auth_enabled}
