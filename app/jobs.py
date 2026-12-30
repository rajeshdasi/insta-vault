"""Background download queue: fair across users, bounded, with progress and a short-lived file hand-off.

State is in-memory, so run a single server process (the default for uvicorn).
"""
import logging
import re
import secrets
import shutil
import threading
import time
from collections import deque
from pathlib import Path

from . import analytics, categories, db, downloader
from .config import settings

log = logging.getLogger("insta_vault.jobs")

FILE_TTL = 10 * 60          # finished videos are deleted after 10 minutes even if never fetched
JOB_TTL = 30 * 60           # finished jobs disappear from the queue after 30 minutes
MAX_BATCH = 20
MAX_KEPT_PER_USER = 50      # finished jobs remembered per user
PURGE_EVERY = 60
ACTIVE = ("queued", "downloading", "processing")


class RateLimited(Exception):
    pass


class Busy(Exception):
    pass


def _safe_filename(uploader: str, source_url: str, ext: str) -> str:
    code = source_url.rstrip("/").rsplit("/", 1)[-1]
    base = re.sub(r"[^A-Za-z0-9_.-]+", "_", f"{uploader or 'instagram'}_{code}").strip("_")
    return f"{base[:80]}{ext}"


def _rm(paths) -> None:
    for p in paths:
        shutil.rmtree(p, ignore_errors=True)


class JobManager:
    def __init__(self, workers: int, per_hour: int):
        self.workers = max(1, workers)
        self.per_hour = per_hour
        self._lock = threading.Lock()
        self._cv = threading.Condition(self._lock)
        self._jobs: dict[str, dict] = {}
        self._files: dict[str, dict] = {}
        self._history: dict[int, deque] = {}
        self._queues: dict[int, deque] = {}     # user_id -> job ids waiting
        self._turns: deque = deque()            # round-robin order of users with waiting jobs
        self._threads: list[threading.Thread] = []
        self._stop = threading.Event()

    # ----- lifecycle -----
    def start(self) -> None:
        """Wipe temp files left by a previous run, then start workers and the purge timer."""
        _rm([settings.tmp_dir])
        settings.tmp_dir.mkdir(parents=True, exist_ok=True)
        if any(t.is_alive() for t in self._threads):
            return
        self._threads = []
        self._stop.clear()
        for i in range(self.workers):
            t = threading.Thread(target=self._worker, name=f"dl-{i}", daemon=True)
            t.start()
            self._threads.append(t)
        t = threading.Thread(target=self._purge_loop, name="dl-purge", daemon=True)
        t.start()
        self._threads.append(t)

    def stop(self) -> None:
        self._stop.set()
        with self._cv:
            self._cv.notify_all()
        for t in self._threads:
            t.join(timeout=5)

    # ----- public -----
    def submit(self, user_id: int, urls: list[str], category: str | None) -> list[dict]:
        self.purge()
        settings.tmp_dir.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(settings.tmp_dir).free < settings.min_free_mb * 1024 * 1024:
            log.error("Refusing downloads: less than %s MB free in %s", settings.min_free_mb, settings.tmp_dir)
            raise Busy("The server is low on space right now. Please try again in a few minutes.")

        seen, items = set(), []
        for raw in urls[:MAX_BATCH]:
            try:
                n = downloader.normalize_url(raw)
            except downloader.DownloadError as e:
                items.append((raw[:200], None, str(e)))
                continue
            if n not in seen:
                seen.add(n)
                items.append((raw, n, None))

        events, out = [], []
        with self._cv:
            active = {j["url"]: j for j in self._jobs.values() if j["user_id"] == user_id and j["status"] in ACTIVE}
            hist = self._history.setdefault(user_id, deque())
            cutoff = time.time() - 3600
            while hist and hist[0] < cutoff:
                hist.popleft()
            new = [n for _, n, _ in items if n and n not in active]
            invalid = sum(1 for _, n, _ in items if not n)
            if len(hist) + len(new) + invalid > self.per_hour:
                raise RateLimited(f"Limit is {self.per_hour} downloads per hour. Try again a bit later.")
            if len(active) + len(new) > settings.max_queued_per_user:
                raise RateLimited(f"You can have up to {settings.max_queued_per_user} downloads in progress. "
                                  "Wait for some to finish, then add more.")
            waiting = sum(len(q) for q in self._queues.values())
            if waiting + len(new) > settings.max_queue:
                raise Busy("The download queue is full right now. Please try again in a few minutes.")

            now = time.time()
            for raw, n, err in items:
                if n and n in active:
                    out.append(self._public(active[n]))
                    continue
                hist.append(now)
                job = {"id": secrets.token_urlsafe(9), "user_id": user_id, "url": n or raw,
                       "category": (category or "").strip()[:40] or None, "status": "error" if err else "queued",
                       "progress": 0.0, "error": err, "video": None, "file_url": None,
                       "created": now, "updated": now}
                if err:
                    # Invalid input is reported back but never stored (keeps memory bounded).
                    events.append(dict(ok=False, detail=analytics.classify_error(err)))
                else:
                    self._jobs[job["id"]] = job
                    self._queues.setdefault(user_id, deque()).append(job["id"])
                    if user_id not in self._turns:
                        self._turns.append(user_id)
                out.append(self._public(job))
            self._cv.notify_all()
        for e in events:
            analytics.record("download", user_id, **e)
        return out

    def list(self, user_id: int) -> list[dict]:
        self.purge()
        with self._lock:
            jobs = [self._public(j) for j in self._jobs.values() if j["user_id"] == user_id]
        return sorted(jobs, key=lambda j: j["created"], reverse=True)

    def dismiss(self, user_id: int, job_id: str) -> bool:
        with self._lock:
            j = self._jobs.get(job_id)
            if not j or j["user_id"] != user_id or j["status"] in ACTIVE:
                return False
            del self._jobs[job_id]
            return True

    def get_file(self, user_id: int, token: str) -> dict | None:
        """Files can be fetched repeatedly (resume, Range, second tab) until fully sent or expired."""
        with self._lock:
            item = self._files.get(token)
            if not item or item["user_id"] != user_id or item["expires"] < time.time():
                return None
            return dict(item, token=token)

    def finish_file(self, token: str) -> None:
        """Called after a complete (non-Range) response was sent: the server copy is deleted."""
        with self._lock:
            item = self._files.pop(token, None)
            for j in self._jobs.values():
                if j.get("file_url") == f"/api/file/{token}":
                    j["file_url"] = None
                    j["saved"] = True
        if item:
            _rm([item["workdir"]])

    def forget_user(self, user_id: int) -> None:
        with self._lock:
            dirs = [self._files.pop(t)["workdir"] for t in [t for t, f in self._files.items() if f["user_id"] == user_id]]
            for jid in [k for k, j in self._jobs.items() if j["user_id"] == user_id]:
                del self._jobs[jid]
            self._queues.pop(user_id, None)
            if user_id in self._turns:
                self._turns.remove(user_id)
            self._history.pop(user_id, None)
        _rm(dirs)

    def purge(self) -> None:
        now = time.time()
        with self._lock:
            dirs = [self._files.pop(t)["workdir"] for t in [t for t, f in self._files.items() if f["expires"] < now]]
            for jid in [k for k, j in self._jobs.items() if j["status"] in ("done", "error") and j["updated"] < now - JOB_TTL]:
                del self._jobs[jid]
            finished_by_user: dict[int, list] = {}
            for j in self._jobs.values():
                if j.get("file_url") and j["file_url"].rsplit("/", 1)[-1] not in self._files:
                    j["file_url"] = None
                if j["status"] in ("done", "error"):
                    finished_by_user.setdefault(j["user_id"], []).append(j)
            for lst in finished_by_user.values():
                if len(lst) > MAX_KEPT_PER_USER:
                    for j in sorted(lst, key=lambda x: x["updated"])[:-MAX_KEPT_PER_USER]:
                        del self._jobs[j["id"]]
            for uid in [u for u, h in self._history.items() if not h or h[-1] < now - 3600]:
                del self._history[uid]
        _rm(dirs)

    def snapshot(self) -> dict:
        with self._lock:
            return {"queued": sum(1 for j in self._jobs.values() if j["status"] == "queued"),
                    "active": sum(1 for j in self._jobs.values() if j["status"] in ("downloading", "processing"))}

    def wait_idle(self, timeout: float = 10) -> None:  # used by tests
        end = time.time() + timeout
        while time.time() < end:
            with self._lock:
                if not any(j["status"] in ACTIVE for j in self._jobs.values()):
                    return
            time.sleep(0.02)

    # ----- internals -----
    @staticmethod
    def _public(j: dict) -> dict:
        return {k: j.get(k) for k in ("id", "url", "status", "progress", "error", "video", "file_url",
                                      "created", "saved")}

    def _update(self, job_id: str, **kw) -> None:
        with self._lock:
            j = self._jobs.get(job_id)
            if j:
                j.update(kw, updated=time.time())

    def _next_job(self) -> str | None:
        """Round-robin across users so one big batch can't starve everyone else. Caller holds the lock."""
        while self._turns:
            uid = self._turns.popleft()
            q = self._queues.get(uid)
            if not q:
                self._queues.pop(uid, None)
                continue
            job_id = q.popleft()
            if q:
                self._turns.append(uid)
            else:
                self._queues.pop(uid, None)
            if job_id in self._jobs:
                return job_id
        return None

    def _worker(self) -> None:
        while not self._stop.is_set():
            with self._cv:
                job_id = self._next_job()
                while job_id is None and not self._stop.is_set():
                    self._cv.wait(timeout=5)
                    job_id = self._next_job()
            if job_id:
                try:
                    self._run(job_id)
                except Exception:  # pragma: no cover - last-resort guard
                    log.exception("Worker crashed on job %s", job_id)

    def _purge_loop(self) -> None:
        while not self._stop.wait(PURGE_EVERY):
            try:
                self.purge()
            except Exception:  # pragma: no cover
                log.exception("Purge failed")

    def _run(self, job_id: str) -> None:
        with self._lock:
            if job_id not in self._jobs:
                return
            job = dict(self._jobs[job_id])
        self._update(job_id, status="downloading", progress=0.0)
        started = time.time()
        uid = job["user_id"]

        def ms() -> int:
            return int((time.time() - started) * 1000)

        try:
            result = downloader.download(job["url"], progress=lambda st, f: self._update(job_id, status=st, progress=f))
        except downloader.DownloadError as e:
            log.info("Download failed for %s: %s", job["url"], e)
            analytics.record("download", uid, ok=False, detail=analytics.classify_error(str(e)), ms=ms())
            self._update(job_id, status="error", error=str(e))
            return
        except Exception:
            log.exception("Unexpected download error for %s", job["url"])
            analytics.record("download", uid, ok=False, detail="Unexpected error", ms=ms())
            self._update(job_id, status="error", error="Something went wrong on our side. Please try again.")
            return

        try:
            video = self._save(uid, result, job["category"])
        except Exception:
            log.exception("Could not save video for user %s", uid)
            _rm([result.workdir])
            analytics.record("download", uid, ok=False, detail="Could not save", ms=ms())
            self._update(job_id, status="error",
                         error="Downloaded, but couldn't save it to your library. Please try again.")
            return

        token = secrets.token_urlsafe(24)
        size = result.video_path.stat().st_size
        with self._lock:
            keep = job_id in self._jobs   # False if the account was deleted mid-download
            if keep:
                self._files[token] = {
                    "user_id": uid, "workdir": result.workdir, "path": result.video_path, "size": size,
                    "filename": _safe_filename(result.uploader, result.source_url, result.video_path.suffix),
                    "expires": time.time() + FILE_TTL,
                }
        if not keep:
            _rm([result.workdir])
            return
        analytics.record("download", uid, ok=True, ms=ms(), bytes_=size)
        self._update(job_id, status="done", progress=1.0, video=video, file_url=f"/api/file/{token}")

    @staticmethod
    def _save(user_id: int, result: "downloader.DownloadResult", category: str | None) -> dict:
        from .library import get_video  # avoid import cycle
        hashtags = categories.extract_hashtags(result.caption)
        category = category or categories.suggest_category(result.caption, hashtags)
        with db.connect() as c:
            c.execute(
                """INSERT INTO videos (user_id, source_url, title, uploader, uploader_name, caption, hashtags,
                                       duration, category, posted_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(user_id, source_url) DO UPDATE SET
                     title=excluded.title, uploader=excluded.uploader, uploader_name=excluded.uploader_name,
                     caption=excluded.caption, hashtags=excluded.hashtags, duration=excluded.duration,
                     posted_at=excluded.posted_at, downloaded_at=CURRENT_TIMESTAMP""",
                (user_id, result.source_url, result.title, result.uploader, result.uploader_name or None,
                 result.caption, " ".join(hashtags), result.duration, category, result.posted_at),
            )
            vid = c.execute("SELECT id FROM videos WHERE user_id = ? AND source_url = ?",
                            (user_id, result.source_url)).fetchone()["id"]
            if result.thumb_path and Path(result.thumb_path).exists():
                shutil.copyfile(result.thumb_path, db.THUMB_DIR / f"{vid}.jpg")
                c.execute("UPDATE videos SET has_thumb = 1 WHERE id = ?", (vid,))
        return get_video(user_id, vid)


jobs = JobManager(settings.download_workers, settings.rate_limit_per_hour)
