"""Sessions (hashed tokens in SQLite) and the current-user dependency."""
import hashlib
import hmac
import secrets
import time

from fastapi import HTTPException, Request, Response

from . import analytics, db
from .config import settings

SESSION_COOKIE = "iv_session"
SESSION_TTL = 60 * 60 * 24 * 30  # 30 days


def _h(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_session(user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    now = int(time.time())
    with db.connect() as c:
        c.execute("DELETE FROM sessions WHERE expires_at < ?", (now,))
        c.execute("INSERT INTO sessions (token_hash, user_id, expires_at) VALUES (?, ?, ?)",
                  (_h(token), user_id, now + SESSION_TTL))
    return token


def set_session_cookie(resp: Response, token: str) -> None:
    resp.set_cookie(SESSION_COOKIE, token, max_age=SESSION_TTL, httponly=True,
                    samesite="lax", secure=settings.secure_cookies, path="/")


def destroy_session(token: str) -> None:
    with db.connect() as c:
        c.execute("DELETE FROM sessions WHERE token_hash = ?", (_h(token),))


def optional_user(request: Request) -> dict | None:
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    with db.connect() as c:
        row = c.execute(
            "SELECT u.id, u.display_name, u.email, u.has_avatar FROM sessions s "
            "JOIN users u ON u.id = s.user_id WHERE s.token_hash = ? AND s.expires_at > ?",
            (_h(token), int(time.time())),
        ).fetchone()
    return dict(row) if row else None


def current_user(request: Request) -> dict:
    """FastAPI dependency: returns the logged-in user row or raises 401."""
    user = optional_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Not logged in")
    analytics.touch_active(user["id"])
    return user


# ----- legacy (v1) password accounts: only used to claim an old library -----
def verify_legacy_password(password: str, stored: str) -> bool:
    salt_hex, digest_hex = stored.split("$", 1)
    digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt_hex), n=2**14, r=8, p=1)
    return hmac.compare_digest(digest.hex(), digest_hex)


def hash_legacy_password(password: str) -> str:  # used by tests to fabricate v1 data
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
    return f"{salt.hex()}${digest.hex()}"
