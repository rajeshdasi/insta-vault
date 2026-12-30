from datetime import datetime, timezone

from app import db
from conftest import login, new_client, submit


def test_non_admin_forbidden(client, fake_oauth):
    assert client.get("/api/admin/stats").status_code == 401
    login(client, "x")
    assert client.get("/api/me").json()["is_admin"] is False
    assert client.get("/api/admin/stats").status_code == 403
    assert client.get("/api/admin/users").status_code == 403


def test_unverified_email_is_not_admin(client, fake_oauth):
    fake_oauth.profiles["google"].update(email="admin@example.com", email_verified=False)
    login(client, "google")
    assert client.get("/api/admin/stats").status_code == 403


def test_stats(fake_oauth, fake_download):
    fake_oauth.profiles["google"].update(sub="g-admin", email="admin@example.com", email_verified=True)
    admin = new_client()
    login(admin, "google")
    assert admin.get("/api/me").json()["is_admin"] is True

    u1, u2 = new_client(), new_client()
    login(u1, "x")
    login(u2, "facebook")
    login(u2, "facebook")  # returning login
    fake_download["fail"]["FAIL1"] = "No video found in that post (it may be a photo)."
    submit(u1, "instagram.com/reel/S1", "instagram.com/reel/S2", "instagram.com/reel/FAIL1", "https://bad.com/x")
    submit(u2, "instagram.com/reel/S3")
    job = next(j for j in u1.get("/api/jobs").json() if j["file_url"])
    u1.get(job["file_url"])

    r = admin.get("/api/admin/stats?days=14")
    assert r.status_code == 200
    s = r.json()
    assert s["days"] == 14
    assert s["users"]["total"] == 3 and s["users"]["new"] == 3
    assert s["users"]["dau"] == 3 and s["users"]["mau"] == 3
    d = s["downloads"]
    assert (d["succeeded"], d["failed"]) == (3, 2)
    assert d["success_rate"] == 0.6
    assert d["median_ms"] is not None and d["bytes_served"] > 0
    assert s["library"] == {"videos": 3, "libraries": 2, "avg_per_library": 1.5}
    assert s["queue"] == {"active": 0, "queued": 0}

    for name in ("signups", "active", "downloads"):
        assert len(s["series"][name]) == 14
    today = datetime.now(timezone.utc).date().isoformat()
    assert s["series"]["downloads"][-1] == {"day": today, "ok": 3, "failed": 2}
    assert s["series"]["downloads"][0]["ok"] == 0  # zero-filled
    assert s["series"]["signups"][-1]["n"] == 3

    b = s["breakdowns"]
    assert {p["label"]: p["n"] for p in b["providers"]} == {"google": 1, "x": 1, "facebook": 1}
    assert {p["label"]: p["n"] for p in b["logins"]}["facebook"] == 2
    assert {e["label"]: e["n"] for e in b["errors"]} == {"Post has no video": 1, "Invalid link": 1}
    assert b["categories"] == [{"label": "Food", "n": 3}]
    assert b["creators"] == [{"label": "chef_mario", "n": 3}]

    page = admin.get("/api/admin/users").json()
    assert page["total"] == 3 and len(page["users"]) == 3
    users = page["users"]
    assert admin.get("/api/admin/users?q=Fay").json()["total"] == 1
    assert len(admin.get("/api/admin/users?limit=1&offset=1").json()["users"]) == 1
    row = next(u for u in users if u["providers"] == ["x"])
    assert row["videos"] == 2 and row["downloads"] == 2 and row["last_active"] == today

    assert len(admin.get("/api/admin/stats?days=9999").json()["series"]["active"]) == 365


def test_stats_exclude_legacy_ghost_users(client, fake_oauth):
    fake_oauth.profiles["google"].update(email="admin@example.com")
    login(client, "google")
    with db.connect() as c:
        c.execute("INSERT INTO users (display_name) VALUES ('legacy-only')")
    s = client.get("/api/admin/stats").json()
    assert s["users"]["total"] == 1
    assert client.get("/api/admin/users").json()["total"] == 1


def test_dev_user_is_admin(client):
    client.get("/auth/dev/start")
    assert client.get("/api/admin/stats").status_code == 200
