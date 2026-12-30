import sqlite3

from app import auth, db
from conftest import login, new_client

V1 = """
CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL COLLATE NOCASE, pw_hash TEXT NOT NULL,
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE sessions (token TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                       expires_at INTEGER NOT NULL);
CREATE TABLE videos (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    source_url TEXT NOT NULL, title TEXT, uploader TEXT, caption TEXT, hashtags TEXT, duration REAL,
    category TEXT NOT NULL DEFAULT 'Other', has_thumb INTEGER NOT NULL DEFAULT 0,
    downloaded_at TEXT DEFAULT CURRENT_TIMESTAMP, UNIQUE(user_id, source_url));
"""


def _make_v1(path):
    path.unlink(missing_ok=True)
    for suffix in ("-wal", "-shm"):
        path.with_name(path.name + suffix).unlink(missing_ok=True)
    c = sqlite3.connect(path)
    c.executescript(V1)
    c.execute("INSERT INTO users (id, username, pw_hash) VALUES (1, 'admin', ?)", (auth.hash_legacy_password("secret123"),))
    c.execute("INSERT INTO users (id, username, pw_hash) VALUES (2, 'bob', ?)", (auth.hash_legacy_password("bobpass99"),))
    c.execute("INSERT INTO sessions VALUES ('t', 1, 9999999999)")
    c.execute("INSERT INTO videos (user_id, source_url, title, category, has_thumb) "
              "VALUES (1, 'https://www.instagram.com/reel/OLD1/', 'Old one', 'Travel', 1)")
    c.execute("INSERT INTO videos (user_id, source_url, title) VALUES (1, 'https://www.instagram.com/reel/DUP/', 'dup')")
    c.execute("INSERT INTO videos (user_id, source_url, title) VALUES (2, 'https://www.instagram.com/reel/BOB/', 'bob')")
    c.commit()
    c.close()


def test_migrate_and_claim(fake_oauth):
    _make_v1(db.DB_PATH)
    db.init_db()
    db.init_db()  # idempotent
    assert db.DB_PATH.with_name("vault.db.bak-v1").exists()
    with db.connect() as c:
        assert c.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
        assert {r[0] for r in c.execute("SELECT username FROM legacy_accounts")} == {"admin", "bob"}
        assert c.execute("SELECT COUNT(*) FROM videos").fetchone()[0] == 3
        v = c.execute("SELECT * FROM videos WHERE title = 'Old one'").fetchone()
        assert v["favorite"] == 0 and v["note"] == "" and v["category"] == "Travel"
        assert c.execute("PRAGMA foreign_key_check").fetchall() == []

    cl = new_client()
    login(cl, "google")
    me = cl.get("/api/me").json()
    assert me["legacy_import_available"] is True
    # seed a duplicate in the new account to exercise de-dupe
    with db.connect() as c:
        c.execute("INSERT INTO videos (user_id, source_url, title) VALUES (?, 'https://www.instagram.com/reel/DUP/', 'new dup')",
                  (me["id"],))
    assert cl.post("/api/legacy/claim", json={"username": "admin", "password": "wrong"}).status_code == 401
    assert cl.post("/api/legacy/claim", json={"username": "nobody", "password": "x"}).status_code == 401
    r = cl.post("/api/legacy/claim", json={"username": "ADMIN", "password": "secret123"})
    assert r.status_code == 200 and r.json()["moved"] == 1
    titles = sorted(v["title"] for v in cl.get("/api/videos").json())
    assert titles == ["Old one", "new dup"]
    assert cl.post("/api/legacy/claim", json={"username": "admin", "password": "secret123"}).status_code == 401
    with db.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM users WHERE id = 1").fetchone()[0] == 0
    assert cl.get("/api/me").json()["legacy_import_available"] is True  # bob still unclaimed
    cl.post("/api/legacy/claim", json={"username": "bob", "password": "bobpass99"})
    assert cl.get("/api/me").json()["legacy_import_available"] is False
    assert len(cl.get("/api/videos").json()) == 3


def test_fresh_db_has_no_legacy(client, fake_oauth):
    login(client, "google")
    assert client.get("/api/me").json()["legacy_import_available"] is False
    assert not db.DB_PATH.with_name("vault.db.bak-v1").exists()
