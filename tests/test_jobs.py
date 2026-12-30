from app import jobs as jobs_mod
from conftest import done_jobs, login, new_client, submit


def test_requires_login(client):
    assert client.get("/api/jobs").status_code == 401
    assert client.post("/api/jobs", json={"urls": ["https://instagram.com/reel/A/"]}).status_code == 401
    assert client.get("/api/videos").status_code == 401


def test_batch_dedupe_invalid_and_done(client, fake_oauth, fake_download):
    login(client, "google")
    out = submit(client, "https://www.instagram.com/reel/AAA/?igsh=1", "instagram.com/reel/AAA",
                 "https://example.com/x.mp4", "https://www.instagram.com/p/BBB/")
    assert len(out) == 3
    assert out[1]["status"] == "error" and "instagram.com" in out[1]["error"]
    assert fake_download["calls"] == 2
    jobs = done_jobs(client)
    a = jobs["https://www.instagram.com/reel/AAA/"]
    assert a["status"] == "done" and a["progress"] == 1.0 and a["video"]["category"] == "Food"
    assert a["video"]["posted_at"] == "2026-01-02" and a["video"]["hashtags"] == ["food", "pasta"]
    assert len(client.get("/api/videos").json()) == 2


def test_resubmit_while_active_returns_same_job(client, fake_oauth, monkeypatch):
    import threading
    gate = threading.Event()
    from app import downloader

    def slow(url, progress=None):
        gate.wait(5)
        raise downloader.DownloadError("No video found in that post (it may be a photo).")

    monkeypatch.setattr(downloader, "download", slow)
    login(client, "google")
    first = client.post("/api/jobs", json={"urls": ["instagram.com/reel/SLOW"]}).json()[0]
    second = client.post("/api/jobs", json={"urls": ["instagram.com/reel/SLOW"]}).json()[0]
    assert first["id"] == second["id"]
    assert client.delete(f"/api/jobs/{first['id']}").status_code == 404  # can't dismiss active job
    gate.set()
    jobs_mod.jobs.wait_idle()
    j = done_jobs(client)["https://www.instagram.com/reel/SLOW/"]
    assert j["status"] == "error" and "photo" in j["error"]
    assert client.delete(f"/api/jobs/{j['id']}").status_code == 200
    assert client.get("/api/jobs").json() == []


def test_file_single_use_and_deleted(client, fake_oauth, fake_download):
    login(client, "google")
    submit(client, "instagram.com/reel/FILE1")
    j = done_jobs(client)["https://www.instagram.com/reel/FILE1/"]
    f = client.get(j["file_url"])
    assert f.status_code == 200 and b"ftyp" in f.content[:16]
    assert 'filename="chef_mario_FILE1.mp4"' in f.headers["content-disposition"]
    assert not fake_download["workdirs"][0].exists()
    assert client.get(j["file_url"]).status_code == 404
    j2 = done_jobs(client)["https://www.instagram.com/reel/FILE1/"]
    assert j2["file_url"] is None and j2["saved"] is True


def test_expired_files_purged(client, fake_oauth, fake_download):
    login(client, "google")
    submit(client, "instagram.com/reel/OLD1")
    j = done_jobs(client)["https://www.instagram.com/reel/OLD1/"]
    for f in jobs_mod.jobs._files.values():
        f["expires"] = 0
    jobs_mod.jobs.purge()
    assert not fake_download["workdirs"][0].exists()
    assert client.get(j["file_url"]).status_code == 404


def test_redownload_keeps_category(client, fake_oauth, fake_download):
    login(client, "google")
    submit(client, "instagram.com/reel/KEEP")
    vid = client.get("/api/videos").json()[0]["id"]
    client.patch(f"/api/videos/{vid}", json={"category": "Favourites"})
    submit(client, "instagram.com/reel/KEEP")
    vids = client.get("/api/videos").json()
    assert len(vids) == 1 and vids[0]["category"] == "Favourites"


def test_explicit_category(client, fake_oauth, fake_download):
    login(client, "google")
    submit(client, "instagram.com/reel/CAT1", category="  Recipes ")
    assert client.get("/api/videos").json()[0]["category"] == "Recipes"


def test_rate_limit(client, fake_oauth, fake_download, monkeypatch):
    monkeypatch.setattr(jobs_mod.jobs, "per_hour", 2)
    login(client, "google")
    submit(client, "instagram.com/reel/R1", "instagram.com/reel/R2")
    r = client.post("/api/jobs", json={"urls": ["instagram.com/reel/R3"]})
    assert r.status_code == 429 and "2 downloads per hour" in r.json()["detail"]


def test_isolation(fake_oauth, fake_download):
    a, b = new_client(), new_client()
    login(a, "google")
    login(b, "x")
    submit(a, "instagram.com/reel/MINE")
    j = done_jobs(a)["https://www.instagram.com/reel/MINE/"]
    vid = j["video"]["id"]
    assert b.get("/api/jobs").json() == []
    assert b.get("/api/videos").json() == []
    assert b.get(j["file_url"]).status_code == 404
    assert b.get(f"/api/thumbs/{vid}").status_code == 404
    assert b.patch(f"/api/videos/{vid}", json={"favorite": True}).status_code == 404
    assert b.delete(f"/api/videos/{vid}").status_code == 404
    assert b.delete(f"/api/jobs/{j['id']}").status_code == 404
    assert a.get(j["file_url"]).status_code == 200  # owner still can
