"""Library, account and download-queue API routes."""
import csv
import io
import json
import secrets
import threading
import time
from collections import deque
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, StringConstraints
from starlette.background import BackgroundTask

from . import analytics, auth, categories, db, oauth
from .jobs import Busy, RateLimited, jobs

router = APIRouter(prefix="/api")


# ---------- models ----------
class JobRequest(BaseModel):
    urls: list[Annotated[str, StringConstraints(max_length=500)]] = Field(min_length=1, max_length=20)
    category: str | None = Field(default=None, max_length=40)


class VideoUpdate(BaseModel):
    category: str | None = Field(default=None, max_length=40)
    favorite: bool | None = None
    note: str | None = Field(default=None, max_length=2000)


class BulkAction(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=1000)
    action: str = Field(pattern="^(move|delete|favorite|unfavorite)$")
    category: str | None = Field(default=None, max_length=40)


class Rename(BaseModel):
    old: str = Field(min_length=1, max_length=40)
    new: str = Field(min_length=1, max_length=40)


class CategoryName(BaseModel):
    name: str = Field(min_length=1, max_length=40)


class LegacyClaim(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


# ---------- helpers ----------
def _row_to_video(r) -> dict:
    return {
        "id": r["id"], "source_url": r["source_url"], "title": categories.nice_title(r["title"], r["caption"]), "uploader": r["uploader"],
        "uploader_name": r["uploader_name"] or "", "caption": r["caption"], "hashtags": (r["hashtags"] or "").split(), "duration": r["duration"],
        "category": r["category"], "downloaded_at": r["downloaded_at"], "posted_at": r["posted_at"],
        "favorite": bool(r["favorite"]), "note": r["note"] or "",
        "thumb_url": f"/api/thumbs/{r['id']}" if r["has_thumb"] else None,
    }


def get_video(user_id: int, video_id: int) -> dict:
    with db.connect() as c:
        r = c.execute("SELECT * FROM videos WHERE id = ? AND user_id = ?", (video_id, user_id)).fetchone()
    if not r:
        raise HTTPException(404, "Not found")
    return _row_to_video(r)


def is_admin(user_id: int) -> bool:
    from .admin import is_admin as _is_admin
    return _is_admin(user_id)


def _clean_cat(name: str) -> str:
    name = " ".join(name.split())
    if not name:
        raise HTTPException(422, "Category name can't be empty.")
    return name


# ---------- account ----------
@router.get("/auth/providers")
def providers():
    return oauth.enabled_providers()


@router.get("/me")
def me(user=Depends(auth.current_user)):
    with db.connect() as c:
        idents = [dict(r) for r in c.execute(
            "SELECT id, provider, subject, display_name, handle, email, created_at FROM identities "
            "WHERE user_id = ? ORDER BY created_at, id", (user["id"],))]
    legacy = _legacy_claim_open()
    return {"id": user["id"], "name": user["display_name"], "email": user["email"],
            "avatar_url": "/api/avatar" if user["has_avatar"] else None,
            "identities": idents, "providers": oauth.enabled_providers(), "legacy_import_available": legacy,
            "is_admin": is_admin(user["id"]),
            "admin_ids": [f"{i['provider']}:{i['subject']}" for i in idents]}


@router.post("/logout")
def logout(request: Request, response: Response):
    token = request.cookies.get(auth.SESSION_COOKIE)
    if token:
        auth.destroy_session(token)
    response.delete_cookie(auth.SESSION_COOKIE, path="/")
    return {"ok": True}


@router.delete("/me")
def delete_account(response: Response, user=Depends(auth.current_user)):
    with db.connect() as c:
        ids = [r[0] for r in c.execute("SELECT id FROM videos WHERE user_id = ?", (user["id"],))]
        c.execute("DELETE FROM users WHERE id = ?", (user["id"],))  # cascades identities/sessions/videos
    for vid in ids:
        (db.THUMB_DIR / f"{vid}.jpg").unlink(missing_ok=True)
    (db.AVATAR_DIR / str(user["id"])).unlink(missing_ok=True)
    jobs.forget_user(user["id"])
    analytics.record("account_deleted")
    response.delete_cookie(auth.SESSION_COOKIE, path="/")
    return {"ok": True}


@router.delete("/identities/{identity_id}")
def unlink(identity_id: int, user=Depends(auth.current_user)):
    with db.connect() as c:
        row = c.execute("SELECT id FROM identities WHERE id = ? AND user_id = ?", (identity_id, user["id"])).fetchone()
        if not row:
            raise HTTPException(404, "Not linked")
        remaining = c.execute("SELECT COUNT(*) FROM identities WHERE user_id = ? AND id != ?",
                              (user["id"], identity_id)).fetchone()[0]
        if remaining < 1:
            raise HTTPException(400, "You can't remove your only sign-in method. Link another one first.")
        c.execute("DELETE FROM identities WHERE id = ? AND user_id = ?", (identity_id, user["id"]))
    return {"ok": True}


@router.get("/avatar")
def avatar(user=Depends(auth.current_user)):
    path = db.AVATAR_DIR / str(user["id"])
    if not path.exists():
        raise HTTPException(404)
    head = path.read_bytes()[:12]
    mt = ("image/png" if head.startswith(b"\x89PNG") else "image/gif" if head.startswith(b"GIF8")
          else "image/webp" if head[8:12] == b"WEBP" else "image/jpeg")
    return FileResponse(path, media_type=mt, headers={"Cache-Control": "private, max-age=3600"})


LEGACY_CLAIM_DAYS = 180
_claim_lock = threading.Lock()
_claim_attempts: dict[str, deque] = {}       # "u:<id>" / "n:<username>" -> failure timestamps
_DUMMY_HASH = auth.hash_legacy_password(secrets.token_hex(8))


def _legacy_claim_open() -> bool:
    """Claims are offered only while unclaimed v1 accounts exist and within LEGACY_CLAIM_DAYS of migrating."""
    with db.connect() as c:
        if not c.execute("SELECT 1 FROM legacy_accounts LIMIT 1").fetchone():
            return False
    migrated = db.get_meta("legacy_migrated_at")
    return migrated is None or time.time() - int(migrated) < LEGACY_CLAIM_DAYS * 86400


def _too_many(key: str, limit: int, window: int) -> bool:
    now = time.time()
    with _claim_lock:
        q = _claim_attempts.setdefault(key, deque())
        while q and q[0] < now - window:
            q.popleft()
        return len(q) >= limit


def _fail(*keys: str) -> None:
    with _claim_lock:
        for k in keys:
            _claim_attempts.setdefault(k, deque()).append(time.time())


@router.post("/legacy/claim")
def claim_legacy(body: LegacyClaim, user=Depends(auth.current_user)):
    """Move a v1 username/password library into the signed-in account (proves ownership by password).

    Hardened against guessing: 5 failures per user per 15 min, 10 per username per day, constant-time-ish
    response for unknown usernames, and the window closes LEGACY_CLAIM_DAYS after the migration."""
    if not _legacy_claim_open():
        raise HTTPException(404, "There are no old accounts to import.")
    ukey, nkey = f"u:{user['id']}", f"n:{body.username.lower()}"
    if _too_many(ukey, 5, 900) or _too_many(nkey, 10, 86400):
        analytics.record("legacy_claim_blocked", user["id"])
        raise HTTPException(429, "Too many attempts. Try again later.")
    with db.connect() as c:
        row = c.execute("SELECT * FROM legacy_accounts WHERE username = ?", (body.username,)).fetchone()
    ok = auth.verify_legacy_password(body.password, row["pw_hash"] if row else _DUMMY_HASH) and row is not None
    if not ok:
        _fail(ukey, nkey)
        analytics.record("legacy_claim", user["id"], ok=False)
        raise HTTPException(401, "Wrong username or password.")

    moved, stale_thumbs = 0, []
    with db.connect() as c:
        old = row["user_id"]
        if old != user["id"]:
            # keep the newer entry if both accounts saved the same reel
            dupes = [r[0] for r in c.execute(
                "SELECT id FROM videos WHERE user_id = ? AND source_url IN "
                "(SELECT source_url FROM videos WHERE user_id = ?)", (old, user["id"]))]
            if dupes:
                c.execute(f"DELETE FROM videos WHERE id IN ({','.join('?' * len(dupes))})", dupes)
                stale_thumbs = dupes
            moved = c.execute("UPDATE videos SET user_id = ? WHERE user_id = ?", (user["id"], old)).rowcount
            if not c.execute("SELECT 1 FROM identities WHERE user_id = ?", (old,)).fetchone():
                c.execute("DELETE FROM users WHERE id = ?", (old,))
        c.execute("DELETE FROM legacy_accounts WHERE username = ?", (body.username,))
    _delete_thumbs(stale_thumbs)
    analytics.record("legacy_import", user["id"], ok=True, detail=str(moved))
    return {"moved": moved}


# ---------- downloads ----------
@router.post("/jobs")
def create_jobs(req: JobRequest, user=Depends(auth.current_user)):
    try:
        return jobs.submit(user["id"], req.urls, req.category)
    except RateLimited as e:
        analytics.record("rate_limited", user["id"])
        raise HTTPException(429, str(e))
    except Busy as e:
        raise HTTPException(503, str(e))


@router.get("/jobs")
def list_jobs(user=Depends(auth.current_user)):
    return jobs.list(user["id"])


@router.delete("/jobs/{job_id}")
def dismiss_job(job_id: str, user=Depends(auth.current_user)):
    if not jobs.dismiss(user["id"], job_id):
        raise HTTPException(404)
    return {"ok": True}


@router.get("/file/{token}")
def fetch_file(token: str, request: Request, user=Depends(auth.current_user)):
    """Streams the video. Range requests and retries work until one complete download (then the server
    copy is deleted) or until it expires after 10 minutes."""
    item = jobs.get_file(user["id"], token)
    if not item:
        raise HTTPException(404, "This download link has expired. Download the video again.")
    partial = "range" in request.headers
    if not partial:
        analytics.record("file_served", user["id"], bytes_=item["size"])
    return FileResponse(item["path"], media_type="video/mp4", filename=item["filename"],
                        background=None if partial else BackgroundTask(jobs.finish_file, token))


# ---------- library ----------
@router.get("/videos")
def list_videos(user=Depends(auth.current_user)):
    with db.connect() as c:
        rows = c.execute("SELECT * FROM videos WHERE user_id = ? ORDER BY downloaded_at DESC, id DESC",
                         (user["id"],)).fetchall()
    return [_row_to_video(r) for r in rows]


@router.patch("/videos/{video_id}")
def update_video(video_id: int, upd: VideoUpdate, user=Depends(auth.current_user)):
    get_video(user["id"], video_id)
    fields = {}
    if upd.category is not None:
        fields["category"] = _clean_cat(upd.category)[:40]
    if upd.favorite is not None:
        fields["favorite"] = int(upd.favorite)
    if upd.note is not None:
        fields["note"] = upd.note.strip()
    if fields:
        sets = ", ".join(f"{k} = ?" for k in fields)
        with db.connect() as c:
            c.execute(f"UPDATE videos SET {sets} WHERE id = ? AND user_id = ?",
                      (*fields.values(), video_id, user["id"]))
    return get_video(user["id"], video_id)


def _delete_thumbs(ids):
    for vid in ids:
        (db.THUMB_DIR / f"{vid}.jpg").unlink(missing_ok=True)


@router.delete("/videos/{video_id}")
def delete_video(video_id: int, user=Depends(auth.current_user)):
    with db.connect() as c:
        cur = c.execute("DELETE FROM videos WHERE id = ? AND user_id = ?", (video_id, user["id"]))
    if not cur.rowcount:
        raise HTTPException(404, "Not found")
    _delete_thumbs([video_id])
    return {"ok": True}


@router.post("/videos/bulk")
def bulk(body: BulkAction, user=Depends(auth.current_user)):
    marks = ",".join("?" * len(body.ids))
    where = f"user_id = ? AND id IN ({marks})"
    args = (user["id"], *body.ids)
    with db.connect() as c:
        owned = [r[0] for r in c.execute(f"SELECT id FROM videos WHERE {where}", args)]
        if body.action == "move":
            if not body.category:
                raise HTTPException(422, "Pick a category.")
            c.execute(f"UPDATE videos SET category = ? WHERE {where}", (_clean_cat(body.category), *args))
        elif body.action == "delete":
            c.execute(f"DELETE FROM videos WHERE {where}", args)
        else:
            c.execute(f"UPDATE videos SET favorite = ? WHERE {where}", (int(body.action == "favorite"), *args))
    if body.action == "delete":
        _delete_thumbs(owned)
    return {"count": len(owned)}


@router.get("/categories")
def list_categories(user=Depends(auth.current_user)):
    with db.connect() as c:
        used = [r[0] for r in c.execute("SELECT DISTINCT category FROM videos WHERE user_id = ?", (user["id"],))]
    extra = sorted(set(used) - set(categories.DEFAULT_CATEGORIES), key=str.lower)
    return categories.DEFAULT_CATEGORIES[:-1] + extra + ["Other"]


@router.post("/categories/rename")
def rename_category(body: Rename, user=Depends(auth.current_user)):
    with db.connect() as c:
        n = c.execute("UPDATE videos SET category = ? WHERE user_id = ? AND category = ?",
                      (_clean_cat(body.new), user["id"], body.old)).rowcount
    return {"count": n}


@router.post("/categories/delete")
def delete_category(body: CategoryName, user=Depends(auth.current_user)):
    with db.connect() as c:
        n = c.execute("UPDATE videos SET category = 'Other' WHERE user_id = ? AND category = ?",
                      (user["id"], body.name)).rowcount
    return {"count": n}


EXPORT_FIELDS = ["source_url", "title", "uploader", "uploader_name", "category", "favorite", "hashtags", "duration",
                 "posted_at", "downloaded_at", "note", "caption"]


def _csv_safe(value):
    """Stop spreadsheet formula injection from creator-written captions/titles."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


@router.get("/export")
def export(format: str = "json", user=Depends(auth.current_user)):
    videos = list_videos(user)
    if format == "csv":
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=EXPORT_FIELDS, extrasaction="ignore")
        w.writeheader()
        for v in videos:
            w.writerow({k: _csv_safe(x) for k, x in {**v, "hashtags": " ".join(v["hashtags"])}.items()})
        body, mt, ext = buf.getvalue(), "text/csv", "csv"
    else:
        body = json.dumps([{k: v[k] for k in EXPORT_FIELDS} for v in videos], indent=2, ensure_ascii=False)
        mt, ext = "application/json", "json"
    return Response(body, media_type=mt,
                    headers={"Content-Disposition": f'attachment; filename="insta-vault-library.{ext}"'})


@router.get("/thumbs/{video_id}")
def thumb(video_id: int, user=Depends(auth.current_user)):
    v = get_video(user["id"], video_id)  # ownership check
    path = db.THUMB_DIR / f"{video_id}.jpg"
    if not v["thumb_url"] or not path.exists():
        raise HTTPException(404, "No thumbnail")
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})
