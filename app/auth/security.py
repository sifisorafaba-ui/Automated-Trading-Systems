"""Password hashing and signed session tokens (standard library only).

* Passwords: scrypt (n=2^14, r=8, p=1, 16-byte salt). Stored as
  "scrypt$<n>$<r>$<p>$<salt b64>$<hash b64>". Verified in constant time.
* Sessions: base64url(JSON {sub, role, exp}) + "." + base64url(HMAC-SHA256). The key is
  SECRET_KEY from .env, else a random key generated once into data/secret.key (not committed).
"""

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from pathlib import Path

N, R, P = 2**14, 8, 1
MIN_PASSWORD = 10


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def hash_password(password: str) -> str:
    if len(password) < MIN_PASSWORD:
        raise ValueError(f"password must be at least {MIN_PASSWORD} characters")
    salt = os.urandom(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=N, r=R, p=P, dklen=32)
    return f"scrypt${N}${R}${P}${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, digest = stored.split("$")
        if algo != "scrypt":
            return False
        got = hashlib.scrypt(password.encode(), salt=_unb64(salt), n=int(n), r=int(r),
                             p=int(p), dklen=len(_unb64(digest)))
        return hmac.compare_digest(got, _unb64(digest))
    except (ValueError, TypeError):
        return False


def secret_key(configured: str | None, data_dir: str = "data") -> bytes:
    if configured:
        return configured.encode()
    path = Path(data_dir) / "secret.key"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(secrets.token_hex(32), encoding="utf-8")
    return path.read_text(encoding="utf-8").strip().encode()


def make_token(key: bytes, username: str, role: str, hours: int, now: float | None = None) -> str:
    body = _b64(json.dumps({"sub": username, "role": role,
                            "exp": int((now or time.time()) + hours * 3600)}).encode())
    sig = _b64(hmac.new(key, body.encode(), hashlib.sha256).digest())
    return f"{body}.{sig}"


def read_token(key: bytes, token: str, now: float | None = None) -> dict | None:
    """Claims if the signature is valid and not expired, else None."""
    try:
        body, sig = token.split(".")
        good = _b64(hmac.new(key, body.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(sig, good):
            return None
        claims = json.loads(_unb64(body))
        if claims["exp"] < (now or time.time()):
            return None
        return claims
    except (ValueError, KeyError, TypeError):
        return None
