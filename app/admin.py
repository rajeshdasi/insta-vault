"""Admin-only analytics API. Admins are configured with ADMIN_ACCOUNTS=provider:email-or-handle,..."""
import time
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException

from . import auth, db
from .config import settings
from .jobs import jobs

router = APIRouter(prefix="/api/admin")


def is_admin(user_id: int) -> bool:
    with db.connect() as c:
        rows = c.execute("SELECT provider, subject, email, handle FROM identities WHERE user_id = ?",
                         (user_id,)).fetchall()
    for r in rows:
        if r["provider"] == "dev" and settings.dev_login:
            return True
        # Only permanent ids count (handles can be renamed and re-registered by someone else).
        # Google emails are stored only when Google says they're verified, so those are accepted too.
        candidates = [r["subject"]] + ([r["email"]] if r["provider"] == "google" and r["email"] else [])
        if any(f"{r['provider']}:{v}".lower() in settings.admin_accounts for v in candidates):
            return True
    return False


def require_admin(user=Depends(auth.current_user)) -> dict:
    if not is_admin(user["id"]):
        raise HTTPException(403, "Admins only.")
    return user


def _days(n: int) -> list[str]:
    today = datetime.now(timezone.utc).date()
    return [(today - timedelta(days=i)).isoformat() for i in range(n - 1, -1, -1)]


def _series(rows, days, keys=("n",)) -> list[dict]:
    by_day = {r["day"]: r for r in rows}
    return [{"day": d, **{k: (by_day[d][k] if d in by_day and by_day[d][k] is not None else 0) for k in keys}}
            for d in days]


def _pct(values: list[int], p: float) -> int | None:
    if not values:
        return None
    values = sorted(values)
    return values[min(len(values) - 1, int(round(p * (len(values) - 1))))]


@router.get("/stats")
def stats(days: int = 30, _admin=Depends(require_admin)):
    days = max(1, min(days, 365))
    day_list = _days(days)
    start_day = day_list[0]
    # Totals and deltas use rolling windows (last N x 24h vs the N x 24h before), so a partly-finished
    # today isn't compared against a full previous period. Daily series stay calendar days (UTC).
    now_ts = int(time.time())
    start_ts = now_ts - days * 86400
    prev_start_ts = start_ts - days * 86400
    series_start_ts = int(datetime.fromisoformat(start_day).replace(tzinfo=timezone.utc).timestamp())
    today = day_list[-1]

    with db.connect() as c:
        real_users = "SELECT DISTINCT user_id FROM identities"
        q = lambda sql, *a: c.execute(sql, a).fetchone()[0]  # noqa: E731

        users_total = q(f"SELECT COUNT(*) FROM users WHERE id IN ({real_users})")
        new_users = q(f"SELECT COUNT(*) FROM users WHERE id IN ({real_users}) "
                      "AND created_at >= datetime(?, 'unixepoch')", start_ts)
        new_users_prev = q(f"SELECT COUNT(*) FROM users WHERE id IN ({real_users}) "
                           "AND created_at >= datetime(?, 'unixepoch') AND created_at < datetime(?, 'unixepoch')",
                           prev_start_ts, start_ts)
        dau = q("SELECT COUNT(*) FROM daily_active WHERE day = ?", today)
        wau = q("SELECT COUNT(DISTINCT user_id) FROM daily_active WHERE day >= ?", _days(7)[0])
        mau = q("SELECT COUNT(DISTINCT user_id) FROM daily_active WHERE day >= ?", _days(30)[0])
        active_window = q("SELECT COUNT(DISTINCT user_id) FROM daily_active WHERE day >= ?", start_day)
        # (daily_active has day granularity, so "active" uses calendar days)
        returning = q(f"SELECT COUNT(DISTINCT d.user_id) FROM daily_active d JOIN users u ON u.id = d.user_id "
                      "WHERE d.day >= ? AND date(u.created_at) < ?", start_day, start_day)

        dl = c.execute("SELECT ok, ms, bytes FROM events WHERE type = 'download' AND ts >= ?", (start_ts,)).fetchall()
        dl_prev = q("SELECT COUNT(*) FROM events WHERE type = 'download' AND ok = 1 AND ts >= ? AND ts < ?",
                    prev_start_ts, start_ts)
        ok_ms = [r["ms"] for r in dl if r["ok"] and r["ms"] is not None]
        succeeded = sum(1 for r in dl if r["ok"])
        failed = sum(1 for r in dl if r["ok"] == 0)
        bytes_served = q("SELECT COALESCE(SUM(bytes), 0) FROM events WHERE type = 'file_served' AND ts >= ?", start_ts)
        rate_limited = q("SELECT COUNT(*) FROM events WHERE type = 'rate_limited' AND ts >= ?", start_ts)

        signups_daily = c.execute(
            f"SELECT date(created_at) AS day, COUNT(*) AS n FROM users WHERE id IN ({real_users}) "
            "AND date(created_at) >= ? GROUP BY day", (start_day,)).fetchall()
        active_daily = c.execute("SELECT day, COUNT(*) AS n FROM daily_active WHERE day >= ? GROUP BY day",
                                 (start_day,)).fetchall()
        downloads_daily = c.execute(
            "SELECT date(ts, 'unixepoch') AS day, SUM(ok = 1) AS ok, SUM(ok = 0) AS failed FROM events "
            "WHERE type = 'download' AND ts >= ? GROUP BY day", (series_start_ts,)).fetchall()

        providers = [dict(r) for r in c.execute(
            "SELECT provider AS label, COUNT(DISTINCT user_id) AS n FROM identities GROUP BY provider ORDER BY n DESC")]
        logins = [dict(r) for r in c.execute(
            "SELECT provider AS label, COUNT(*) AS n FROM events WHERE type = 'login' AND ts >= ? "
            "GROUP BY provider ORDER BY n DESC", (start_ts,))]
        errors = [dict(r) for r in c.execute(
            "SELECT COALESCE(detail, 'Other') AS label, COUNT(*) AS n FROM events WHERE type = 'download' AND ok = 0 "
            "AND ts >= ? GROUP BY label ORDER BY n DESC LIMIT 8", (start_ts,))]
        cats = [dict(r) for r in c.execute(
            "SELECT category AS label, COUNT(*) AS n FROM videos GROUP BY category ORDER BY n DESC")]
        creators = [dict(r) for r in c.execute(
            "SELECT uploader AS label, COUNT(*) AS n FROM videos WHERE uploader IS NOT NULL AND uploader != '' "
            "GROUP BY uploader ORDER BY n DESC LIMIT 10")]
        videos_total = q("SELECT COUNT(*) FROM videos")
        libs = q("SELECT COUNT(DISTINCT user_id) FROM videos")

    # fold a long tail into "Other" so bars stay readable
    if len(cats) > 8:
        cats = cats[:7] + [{"label": "Everything else", "n": sum(x["n"] for x in cats[7:])}]

    queue = jobs.snapshot()

    total_dl = succeeded + failed
    return {
        "days": days, "generated_at": int(time.time()),
        "users": {"total": users_total, "new": new_users, "new_prev": new_users_prev,
                  "dau": dau, "wau": wau, "mau": mau, "active": active_window, "returning": returning,
                  "stickiness": round(dau / mau, 3) if mau else None},
        "downloads": {"succeeded": succeeded, "failed": failed, "succeeded_prev": dl_prev,
                      "success_rate": round(succeeded / total_dl, 3) if total_dl else None,
                      "median_ms": _pct(ok_ms, 0.5), "p95_ms": _pct(ok_ms, 0.95),
                      "bytes_served": bytes_served, "rate_limited": rate_limited},
        "library": {"videos": videos_total, "libraries": libs,
                    "avg_per_library": round(videos_total / libs, 1) if libs else 0},
        "queue": queue,
        "series": {
            "signups": _series(signups_daily, day_list),
            "active": _series(active_daily, day_list),
            "downloads": _series(downloads_daily, day_list, ("ok", "failed")),
        },
        "breakdowns": {"providers": providers, "logins": logins, "errors": errors,
                       "categories": cats, "creators": creators},
    }


@router.get("/users")
def users(limit: int = 50, offset: int = 0, q: str = "", _admin=Depends(require_admin)):
    limit, offset = max(1, min(limit, 200)), max(0, offset)
    where, args = "u.id IN (SELECT user_id FROM identities)", []
    if q.strip():
        like = f"%{q.strip()[:100]}%"
        where += (" AND (u.display_name LIKE ? OR u.email LIKE ? OR u.id IN "
                  "(SELECT user_id FROM identities WHERE handle LIKE ? OR email LIKE ?))")
        args += [like] * 4
    with db.connect() as c:
        total = c.execute(f"SELECT COUNT(*) FROM users u WHERE {where}", args).fetchone()[0]
        rows = c.execute(
            f"""SELECT u.id, u.display_name AS name, u.created_at,
                      (SELECT group_concat(provider, ',') FROM identities i WHERE i.user_id = u.id) AS providers,
                      (SELECT MAX(day) FROM daily_active d WHERE d.user_id = u.id) AS last_active,
                      (SELECT COUNT(*) FROM videos v WHERE v.user_id = u.id) AS videos,
                      (SELECT COUNT(*) FROM events e WHERE e.user_id = u.id AND e.type = 'download' AND e.ok = 1)
                        AS downloads
               FROM users u WHERE {where}
               ORDER BY u.created_at DESC, u.id DESC LIMIT ? OFFSET ?""", (*args, limit, offset)).fetchall()
    return {"total": total, "users": [{**dict(r), "providers": (r["providers"] or "").split(",")} for r in rows]}
