"""First-party, privacy-friendly usage analytics. Events are stored in our own SQLite DB only."""
import logging
import threading
import time
from datetime import datetime, timezone

from . import db

log = logging.getLogger("insta_vault.analytics")

_seen: set[tuple[str, int]] = set()
_seen_lock = threading.Lock()


def record(type_: str, user_id: int | None = None, *, provider: str | None = None, ok: bool | None = None,
           detail: str | None = None, ms: int | None = None, bytes_: int | None = None) -> None:
    try:
        with db.connect() as c:
            c.execute("INSERT INTO events (ts, type, user_id, provider, ok, detail, ms, bytes) "
                      "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                      (int(time.time()), type_, user_id, provider, None if ok is None else int(ok),
                       (detail or "")[:200] or None, ms, bytes_))
    except Exception:
        log.exception("Could not record %s event", type_)  # analytics must never break the product


def touch_active(user_id: int) -> None:
    """Marks the user active today (at most one DB write per user per day per process)."""
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    key = (day, user_id)
    with _seen_lock:
        if key in _seen:
            return
        if len(_seen) > 50_000:
            _seen.clear()
        _seen.add(key)
    try:
        with db.connect() as c:
            c.execute("INSERT OR IGNORE INTO daily_active (day, user_id) VALUES (?, ?)", (day, user_id))
    except Exception:
        log.exception("Could not record daily activity")


def classify_error(msg: str) -> str:
    m = (msg or "").lower()
    if "login" in m or "private" in m or "rate limit" in m or "refused" in m:
        return "Instagram blocked / login required"
    if "no video" in m or "photo" in m:
        return "Post has no video"
    if "doesn't look like" in m or "paste an instagram" in m:
        return "Invalid link"
    if "not found" in m or "404" in m or "unavailable" in m:
        return "Post deleted or unavailable"
    if "timed out" in m or "timeout" in m or "network" in m or "connection" in m:
        return "Network error"
    return "Other"
