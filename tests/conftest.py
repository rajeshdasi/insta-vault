import os
import shutil
import subprocess
import tempfile
from pathlib import Path

_BASE = tempfile.mkdtemp(prefix="iv-test-")
os.environ.update({
    "INSTA_VAULT_DATA": _BASE,
    "BASE_URL": "http://testserver",
    "GOOGLE_CLIENT_ID": "gid", "GOOGLE_CLIENT_SECRET": "gsecret",
    "FACEBOOK_CLIENT_ID": "fid", "FACEBOOK_CLIENT_SECRET": "fsecret",
    "X_CLIENT_ID": "xid", "X_CLIENT_SECRET": "xsecret",
    "DEV_LOGIN": "1",
    "ADMIN_ACCOUNTS": "google:admin@example.com",
    "RATE_LIMIT_PER_HOUR": "60",
})

import httpx  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from urllib.parse import parse_qs, urlparse  # noqa: E402

from app import analytics, db, downloader, jobs as jobs_mod, main, oauth  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


@pytest.fixture(autouse=True)
def fresh_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATA_DIR", tmp_path)
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "vault.db")
    monkeypatch.setattr(db, "THUMB_DIR", tmp_path / "thumbs")
    monkeypatch.setattr(db, "AVATAR_DIR", tmp_path / "avatars")
    db.init_db()
    j = jobs_mod.jobs
    j.wait_idle()
    with j._lock:
        j._jobs.clear(); j._files.clear(); j._history.clear(); j._queues.clear(); j._turns.clear()
    monkeypatch.setattr(j, "per_hour", 60)
    analytics._seen.clear()
    yield tmp_path
    j.wait_idle()


@pytest.fixture
def client():
    with TestClient(main.app, follow_redirects=False) as c:
        yield c


def new_client():
    c = TestClient(main.app, follow_redirects=False)
    c.__enter__()
    return c


# ---------- fake OAuth providers ----------
PROFILES = {
    "google": {"sub": "g-1", "name": "Gina Google", "email": "gina@example.com", "email_verified": True,
               "picture": "https://img.example.com/g.png"},
    "facebook": {"id": "f-1", "name": "Fay Facebook", "email": "fay@example.com",
                 "picture": {"data": {"url": "https://img.example.com/f.png", "is_silhouette": False}}},
    "x": {"data": {"id": "x-1", "name": "Xavier", "username": "xav",
                   "profile_image_url": "https://img.example.com/x_normal.png"}},
}


class FakeOAuth:
    def __init__(self):
        self.profiles = {k: (dict(v) if k != "x" else {"data": dict(v["data"])}) for k, v in PROFILES.items()}
        self.requests: list[httpx.Request] = []

    def handler(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        host, path = req.url.host, req.url.path
        if host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "g-token"})
        if host == "openidconnect.googleapis.com":
            assert req.headers["authorization"] == "Bearer g-token"
            return httpx.Response(200, json=self.profiles["google"])
        if host == "graph.facebook.com" and path.endswith("/oauth/access_token"):
            return httpx.Response(200, json={"access_token": "f-token"})
        if host == "graph.facebook.com" and path.endswith("/me"):
            return httpx.Response(200, json=self.profiles["facebook"])
        if host == "api.x.com" and path == "/2/oauth2/token":
            return httpx.Response(200, json={"access_token": "x-token"})
        if host == "api.x.com" and path == "/2/users/me":
            return httpx.Response(200, json=self.profiles["x"])
        if host == "img.example.com":
            return httpx.Response(200, content=PNG)
        return httpx.Response(404, json={"error": "unexpected"})


@pytest.fixture
def fake_oauth(monkeypatch):
    f = FakeOAuth()
    monkeypatch.setattr(oauth, "http_client", lambda: httpx.Client(transport=httpx.MockTransport(f.handler)))
    return f


def start(c, provider, link=False):
    r = c.get(f"/auth/{provider}/start" + ("?link=1" if link else ""))
    assert r.status_code == 303, r.text
    loc = urlparse(r.headers["location"])
    return r, loc, {k: v[0] for k, v in parse_qs(loc.query).items()}


def login(c, provider, link=False):
    _, _, q = start(c, provider, link)
    r = c.get(f"/auth/{provider}/callback", params={"code": "abc", "state": q["state"]})
    assert r.status_code == 303, r.text
    return r


# ---------- fake downloads ----------
@pytest.fixture(scope="session")
def sample_video(tmp_path_factory):
    p = tmp_path_factory.mktemp("media") / "sample.mp4"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=320x568:rate=10",
                    "-t", "2", "-pix_fmt", "yuv420p", str(p)], check=True)
    return p


@pytest.fixture
def fake_download(monkeypatch, sample_video):
    state = {"workdirs": [], "fail": {}, "calls": 0}

    def _fake(url, progress=None):
        state["calls"] += 1
        src = downloader.normalize_url(url)
        code = src.rstrip("/").rsplit("/", 1)[-1]
        if code in state["fail"]:
            raise downloader.DownloadError(state["fail"][code])
        wd = Path(tempfile.mkdtemp(prefix="insta-vault-"))
        state["workdirs"].append(wd)
        vid = wd / "video.mp4"
        shutil.copy(sample_video, vid)
        if progress:
            progress("downloading", 0.5)
            progress("processing", 1.0)
        thumb = downloader._make_thumb(None, vid, wd / "thumb_small.jpg")
        return downloader.DownloadResult(src, wd, vid, thumb, f"Pasta {code}", "chef_mario",
                                         "Quick dinner recipe #food #pasta", 2.0, "2026-01-02")

    monkeypatch.setattr(downloader, "download", _fake)
    return state


def submit(c, *urls, category=None):
    r = c.post("/api/jobs", json={"urls": list(urls), "category": category})
    assert r.status_code == 200, r.text
    jobs_mod.jobs.wait_idle()
    return r.json()


def done_jobs(c):
    return {j["url"]: j for j in c.get("/api/jobs").json()}
