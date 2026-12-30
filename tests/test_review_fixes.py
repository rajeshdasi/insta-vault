"""Regression tests for the issues found in the external review."""
import dataclasses
import os
import shutil
from collections import deque
from pathlib import Path

import pytest

from app import auth, config, db, downloader, jobs as jobs_mod, library
from conftest import login, new_client, submit


# ---------- H2: bounded input / memory ----------
def test_oversized_urls_and_bodies_rejected(client, fake_oauth):
    login(client, "google")
    assert client.post("/api/jobs", json={"urls": ["x" * 501]}).status_code == 422
    big = {"urls": ["instagram.com/reel/A"], "category": "x" * 70_000}
    assert client.post("/api/jobs", json=big).status_code == 413


def test_invalid_links_are_not_stored_but_count_toward_limit(client, fake_oauth, fake_download, monkeypatch):
    login(client, "google")
    monkeypatch.setattr(jobs_mod.jobs, "per_hour", 3)
    r = client.post("/api/jobs", json={"urls": ["https://bad.example/1", "https://bad.example/2"]})
    assert r.status_code == 200 and {j["status"] for j in r.json()} == {"error"}
    assert client.get("/api/jobs").json() == []          # nothing kept in memory
    assert client.post("/api/jobs", json={"urls": ["https://bad.example/3", "https://bad.example/4"]}).status_code == 429


def test_per_user_in_flight_cap(client, fake_oauth, monkeypatch):
    login(client, "google")
    monkeypatch.setattr(jobs_mod, "settings", dataclasses.replace(jobs_mod.settings, max_queued_per_user=2))
    jm = jobs_mod.JobManager(1, 60)          # never started, so jobs stay queued
    uid = client.get("/api/me").json()["id"]
    jm.submit(uid, ["instagram.com/reel/A", "instagram.com/reel/B"], None)
    with pytest.raises(jobs_mod.RateLimited):
        jm.submit(uid, ["instagram.com/reel/C"], None)


# ---------- M3: fairness ----------
def test_round_robin_between_users(fresh_db):
    jm = jobs_mod.JobManager(1, 60)
    jm.submit(1, [f"instagram.com/reel/A{i}" for i in range(5)], None)
    jm.submit(2, ["instagram.com/reel/B0", "instagram.com/reel/B1"], None)
    order = []
    with jm._lock:
        while (jid := jm._next_job()):
            order.append(jm._jobs[jid]["user_id"])
    assert order[:4] == [1, 2, 1, 2] and order[4:] == [1, 1, 1]


# ---------- H3: disk ----------
def test_low_disk_refuses_new_jobs(client, fake_oauth, monkeypatch):
    login(client, "google")
    monkeypatch.setattr(jobs_mod.shutil, "disk_usage", lambda p: shutil._ntuple_diskusage(1, 1, 0))
    r = client.post("/api/jobs", json={"urls": ["instagram.com/reel/A"]})
    assert r.status_code == 503


def test_stale_temp_files_wiped_on_start(fake_oauth):
    stale = config.settings.tmp_dir / "job-left-over"
    stale.mkdir(parents=True, exist_ok=True)
    (stale / "video.mp4").write_bytes(b"x")
    c = new_client()   # lifespan -> jobs.start()
    assert not stale.exists()
    c.__exit__(None, None, None)


# ---------- H3 / M5 / M6: real downloader path with a fake yt-dlp ----------
class FakeYDL:
    """Mimics the parts of yt_dlp.YoutubeDL that download() uses."""
    def __init__(self, info):
        self.info, self.processed = info, None

    def __call__(self, opts):
        self.opts = opts
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def extract_info(self, url, download=True, process=True):
        assert download is False and process is False
        return self.info

    def process_ie_result(self, entry, download=True):
        self.processed = entry
        out = Path(self.opts["outtmpl"].replace("%(ext)s", "mp4"))
        shutil.copy(SAMPLE[0], out)
        return entry


SAMPLE = []


@pytest.fixture
def ydl(monkeypatch, sample_video):
    SAMPLE[:] = [sample_video]

    def make(info):
        f = FakeYDL(info)
        monkeypatch.setattr(downloader.yt_dlp, "YoutubeDL", f)
        return f
    return make


def test_carousel_skips_photos_and_uses_handle(ydl):
    base = {"channel": "chef_mario", "uploader": "Mario Rossi", "description": "Pasta #food", "title": "Post"}
    f = ydl({"_type": "playlist", "webpage_url": "https://www.instagram.com/p/X/", "extractor": "Instagram", **base,
             "entries": [{**base, "id": "1", "formats": []},
                         {**base, "id": "2", "formats": [{"url": "u", "vcodec": "avc1"}], "duration": 9}]})
    r = downloader.download("instagram.com/p/X")
    try:
        assert f.processed["id"] == "2" and f.processed["webpage_url"].endswith("/p/X/")
        assert r.uploader == "chef_mario" and r.uploader_name == "Mario Rossi"
        assert r.workdir.parent == config.settings.tmp_dir
        assert f.opts["max_filesize"] == config.settings.max_video_mb * 1024 * 1024
        assert "height<=1080" in f.opts["format"]
    finally:
        shutil.rmtree(r.workdir, ignore_errors=True)


def test_photo_only_carousel_is_a_clear_error(ydl):
    ydl({"_type": "playlist", "entries": [{"id": "1", "formats": []}]})
    with pytest.raises(downloader.DownloadError, match="photos only"):
        downloader.download("instagram.com/p/X")
    assert not any(config.settings.tmp_dir.glob("job-*"))


def test_cookie_file_copied_per_job(ydl, tmp_path, monkeypatch):
    cookies = tmp_path / "cookies.txt"
    cookies.write_text("# Netscape HTTP Cookie File\n")
    monkeypatch.setattr(downloader, "settings", dataclasses.replace(downloader.settings, ig_cookies_file=str(cookies)))
    f = ydl({"id": "1", "formats": [{"url": "u", "vcodec": "avc1"}], "channel": "a"})
    r = downloader.download("instagram.com/reel/X")
    try:
        assert f.opts["cookiefile"] != str(cookies) and f.opts["cookiefile"].startswith(str(r.workdir))
    finally:
        shutil.rmtree(r.workdir, ignore_errors=True)


# ---------- L7: Range + retries ----------
def test_file_supports_range_and_retry_until_complete(client, fake_oauth, fake_download):
    login(client, "google")
    submit(client, "instagram.com/reel/R1")
    job = next(j for j in client.get("/api/jobs").json() if j["file_url"])
    part = client.get(job["file_url"], headers={"Range": "bytes=0-1"})
    assert part.status_code == 206 and len(part.content) == 2
    assert client.get(job["file_url"]).status_code == 200          # still there after a Range probe
    assert client.get(job["file_url"]).status_code == 404          # gone after a full download
    assert not fake_download["workdirs"][0].exists()


# ---------- H1: legacy claim ----------
def _legacy(username="old", password="hunter22", user_id=None):
    with db.connect() as c:
        if user_id is None:
            user_id = c.execute("INSERT INTO users (display_name) VALUES (?)", (username,)).lastrowid
        c.execute("INSERT INTO legacy_accounts (username, pw_hash, user_id) VALUES (?, ?, ?)",
                  (username, auth.hash_legacy_password(password), user_id))


@pytest.fixture(autouse=True)
def _reset_claims():
    library._claim_attempts.clear()


def test_legacy_claim_is_rate_limited(client, fake_oauth):
    _legacy()
    login(client, "google")
    for _ in range(5):
        assert client.post("/api/legacy/claim", json={"username": "old", "password": "nope"}).status_code == 401
    assert client.post("/api/legacy/claim", json={"username": "old", "password": "hunter22"}).status_code == 429


def test_legacy_claim_window_closes(client, fake_oauth):
    _legacy()
    with db.connect() as c:
        c.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('legacy_migrated_at', '0')")
    login(client, "google")
    assert client.get("/api/me").json()["legacy_import_available"] is False
    assert client.post("/api/legacy/claim", json={"username": "old", "password": "hunter22"}).status_code == 404


def test_unknown_legacy_username_still_hashes(client, fake_oauth, monkeypatch):
    _legacy()
    login(client, "google")
    calls = []
    real = auth.verify_legacy_password
    monkeypatch.setattr(library.auth, "verify_legacy_password", lambda p, h: calls.append(h) or real(p, h))
    assert client.post("/api/legacy/claim", json={"username": "ghost", "password": "x"}).status_code == 401
    assert calls == [library._DUMMY_HASH]


# ---------- M1 / M2: identities & admin ----------
def test_admin_by_handle_is_not_trusted(client, fake_oauth, monkeypatch):
    from app import admin
    monkeypatch.setattr(admin, "settings", dataclasses.replace(admin.settings, dev_login=False,
                                                                admin_accounts=frozenset({"x:xav"})))
    login(client, "x")
    assert client.get("/api/admin/stats").status_code == 403
    monkeypatch.setattr(admin, "settings", dataclasses.replace(admin.settings, admin_accounts=frozenset({"x:x-1"})))
    assert client.get("/api/admin/stats").status_code == 200


def test_second_identity_from_same_provider_rejected(client, fake_oauth):
    login(client, "google")
    fake_oauth.profiles["google"]["sub"] = "g-2"
    r = login(client, "google", link=True)
    assert r.headers["location"] == "/?auth_error=provider_already_linked"
    assert len(client.get("/api/me").json()["identities"]) == 1


def test_callback_error_text_is_not_reflected(client, fake_oauth):
    from conftest import start
    start(client, "google")
    r = client.get("/auth/google/callback", params={"error": "Your account is locked. Call 555"})
    assert r.headers["location"] == "/?auth_error=failed"


# ---------- L2 / L3 / L4 ----------
def test_csv_export_neutralises_formulas(client, fake_oauth, fake_download):
    login(client, "google")
    submit(client, "instagram.com/reel/F1")
    vid = client.get("/api/videos").json()[0]["id"]
    client.patch(f"/api/videos/{vid}", json={"note": "=HYPERLINK(\"http://evil\")"})
    csv_text = client.get("/api/export?format=csv").text
    assert "'=HYPERLINK" in csv_text


def test_ids_are_not_reused(fake_oauth):
    a = new_client()
    login(a, "google")
    first = a.get("/api/me").json()["id"]
    a.delete("/api/me")
    b = new_client()
    login(b, "x")
    assert b.get("/api/me").json()["id"] != first


def test_category_with_slash_can_be_deleted(client, fake_oauth, fake_download):
    login(client, "google")
    submit(client, "instagram.com/reel/S1")
    vid = client.get("/api/videos").json()[0]["id"]
    client.patch(f"/api/videos/{vid}", json={"category": "Food/Drink"})
    assert client.post("/api/categories/delete", json={"name": "Food/Drink"}).json()["count"] == 1


# ---------- L10 ----------
def test_dev_login_ignored_on_public_base_url(monkeypatch):
    monkeypatch.setenv("DEV_LOGIN", "1")
    monkeypatch.setenv("BASE_URL", "https://vault.example.com")
    assert config.load().dev_login is False
    monkeypatch.setenv("BASE_URL", "http://localhost:8000")
    assert config.load().dev_login is True


# ---------- L8 / L3 migration ----------
def test_schema_uses_autoincrement(fresh_db):
    with db.connect() as c:
        sql = c.execute("SELECT sql FROM sqlite_master WHERE name IN ('users','videos')").fetchall()
    assert all("AUTOINCREMENT" in r[0] for r in sql)
