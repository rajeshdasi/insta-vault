import csv
import io

from app import db
from conftest import login, new_client, submit


def _setup(c, *codes):
    submit(c, *[f"instagram.com/reel/{x}" for x in codes])
    return {v["source_url"].rstrip("/").rsplit("/", 1)[-1]: v for v in c.get("/api/videos").json()}


def test_patch_video(client, fake_oauth, fake_download):
    login(client, "google")
    v = _setup(client, "P1")["P1"]
    assert v["thumb_url"] and client.get(v["thumb_url"]).headers["content-type"] == "image/jpeg"
    r = client.patch(f"/api/videos/{v['id']}", json={"category": "  My   Stuff ", "favorite": True, "note": " hi "})
    assert r.status_code == 200
    out = r.json()
    assert (out["category"], out["favorite"], out["note"]) == ("My Stuff", True, "hi")
    assert "My Stuff" in client.get("/api/categories").json()
    assert client.get("/api/categories").json()[-1] == "Other"
    assert client.patch(f"/api/videos/{v['id']}", json={"category": "   "}).status_code == 422
    assert client.patch("/api/videos/9999", json={"favorite": True}).status_code == 404


def test_bulk(fake_oauth, fake_download):
    a, b = new_client(), new_client()
    login(a, "google")
    login(b, "x")
    va = _setup(a, "B1", "B2", "B3")
    vb = _setup(b, "OTHER")["OTHER"]
    ids = [va["B1"]["id"], va["B2"]["id"], vb["id"]]
    r = a.post("/api/videos/bulk", json={"ids": ids, "action": "move", "category": "Saved"})
    assert r.json()["count"] == 2
    assert b.get("/api/videos").json()[0]["category"] == "Food"  # other user's untouched
    assert a.post("/api/videos/bulk", json={"ids": ids, "action": "move"}).status_code == 422
    a.post("/api/videos/bulk", json={"ids": ids, "action": "favorite"})
    favs = {v["id"]: v["favorite"] for v in a.get("/api/videos").json()}
    assert favs[va["B1"]["id"]] and not favs[va["B3"]["id"]]
    assert not b.get("/api/videos").json()[0]["favorite"]
    a.post("/api/videos/bulk", json={"ids": ids, "action": "unfavorite"})
    assert not any(v["favorite"] for v in a.get("/api/videos").json())
    assert a.post("/api/videos/bulk", json={"ids": ids, "action": "explode"}).status_code == 422
    r = a.post("/api/videos/bulk", json={"ids": ids, "action": "delete"})
    assert r.json()["count"] == 2
    assert [v["id"] for v in a.get("/api/videos").json()] == [va["B3"]["id"]]
    assert not (db.THUMB_DIR / f"{va['B1']['id']}.jpg").exists()
    assert (db.THUMB_DIR / f"{vb['id']}.jpg").exists()
    assert len(b.get("/api/videos").json()) == 1


def test_category_rename_and_delete(client, fake_oauth, fake_download):
    login(client, "google")
    _setup(client, "C1", "C2")
    assert client.post("/api/categories/rename", json={"old": "Food", "new": "Cooking"}).json()["count"] == 2
    assert {v["category"] for v in client.get("/api/videos").json()} == {"Cooking"}
    assert client.post("/api/categories/delete", json={"name": "Cooking"}).json()["count"] == 2
    assert {v["category"] for v in client.get("/api/videos").json()} == {"Other"}


def test_delete_single(client, fake_oauth, fake_download):
    login(client, "google")
    v = _setup(client, "D1")["D1"]
    assert client.delete(f"/api/videos/{v['id']}").status_code == 200
    assert client.get("/api/videos").json() == []
    assert not (db.THUMB_DIR / f"{v['id']}.jpg").exists()
    assert client.delete(f"/api/videos/{v['id']}").status_code == 404


def test_export(client, fake_oauth, fake_download):
    login(client, "google")
    _setup(client, "E1", "E2")
    j = client.get("/api/export")
    assert "attachment" in j.headers["content-disposition"]
    data = j.json()
    assert len(data) == 2 and data[0]["hashtags"] == ["food", "pasta"] and "id" not in data[0]
    c = client.get("/api/export?format=csv")
    assert c.headers["content-type"].startswith("text/csv")
    rows = list(csv.DictReader(io.StringIO(c.text)))
    assert len(rows) == 2 and rows[0]["hashtags"] == "food pasta"


def test_delete_account(client, fake_oauth, fake_download):
    login(client, "google")
    v = _setup(client, "Z1")["Z1"]
    uid = client.get("/api/me").json()["id"]
    assert (db.AVATAR_DIR / str(uid)).exists()
    assert client.delete("/api/me").status_code == 200
    assert client.get("/api/me").status_code == 401
    assert not (db.THUMB_DIR / f"{v['id']}.jpg").exists()
    assert not (db.AVATAR_DIR / str(uid)).exists()
    with db.connect() as c:
        for t in ("users", "identities", "sessions", "videos"):
            assert c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] == 0
        assert c.execute("SELECT COUNT(*) FROM events").fetchone()[0] > 0
        assert c.execute("SELECT COUNT(*) FROM events WHERE user_id IS NOT NULL").fetchone()[0] == 0
    # signing in again creates a brand-new, empty account
    login(client, "google")
    assert client.get("/api/videos").json() == []


def test_origin_check(client, fake_oauth):
    login(client, "google")
    r = client.post("/api/logout", headers={"Origin": "https://evil.com"})
    assert r.status_code == 403
    assert client.get("/api/me").status_code == 200
    r = client.patch("/api/videos/1", json={"favorite": True}, headers={"Origin": "https://evil.com"})
    assert r.status_code == 403
    assert client.post("/api/logout", headers={"Origin": "http://testserver"}).status_code == 200


def test_security_headers(client):
    r = client.get("/")
    assert r.status_code == 200
    h = r.headers
    assert "default-src 'self'" in h["content-security-policy"]
    assert h["x-content-type-options"] == "nosniff" and h["referrer-policy"] == "no-referrer"
    assert client.get("/healthz").json() == {"ok": True}
    assert client.get("/docs").status_code == 404


import pytest  # noqa: E402

from app import main  # noqa: E402


@pytest.mark.parametrize("path,file", [("/privacy", "privacy.html"), ("/admin", "admin.html")])
def test_static_pages(client, path, file):
    if not (main.STATIC_DIR / file).exists():
        pytest.skip(f"{file} not created yet")
    r = client.get(path)
    assert r.status_code == 200 and "default-src 'self'" in r.headers["content-security-policy"]
