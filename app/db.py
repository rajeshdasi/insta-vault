"""SQLite storage. Only metadata, thumbnails and avatars are persisted, never video files."""
import sqlite3
import time
from contextlib import contextmanager

from .config import settings

DATA_DIR = settings.data_dir
DB_PATH = DATA_DIR / "vault.db"
THUMB_DIR = DATA_DIR / "thumbs"
AVATAR_DIR = DATA_DIR / "avatars"

SCHEMA_VERSION = 3

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
-- AUTOINCREMENT: ids of deleted users/videos are never handed to someone else.
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    display_name TEXT NOT NULL,
    email TEXT,
    has_avatar INTEGER NOT NULL DEFAULT 0,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS identities (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    subject TEXT NOT NULL,
    display_name TEXT,
    handle TEXT,
    email TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(provider, subject)
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expires_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS oauth_states (
    state TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    verifier TEXT NOT NULL,
    link_user_id INTEGER,
    expires_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS legacy_accounts (
    username TEXT PRIMARY KEY COLLATE NOCASE,
    pw_hash TEXT NOT NULL,
    user_id INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS videos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    source_url TEXT NOT NULL,
    title TEXT,
    uploader TEXT,
    uploader_name TEXT,
    caption TEXT,
    hashtags TEXT,
    duration REAL,
    category TEXT NOT NULL DEFAULT 'Other',
    has_thumb INTEGER NOT NULL DEFAULT 0,
    downloaded_at TEXT DEFAULT CURRENT_TIMESTAMP,
    favorite INTEGER NOT NULL DEFAULT 0,
    note TEXT NOT NULL DEFAULT '',
    posted_at TEXT,
    UNIQUE(user_id, source_url)
);
CREATE INDEX IF NOT EXISTS videos_user ON videos(user_id, downloaded_at);
-- first-party analytics (never leaves this server)
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    ts INTEGER NOT NULL,
    type TEXT NOT NULL,
    user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    provider TEXT,
    ok INTEGER,
    detail TEXT,
    ms INTEGER,
    bytes INTEGER
);
CREATE INDEX IF NOT EXISTS events_type_ts ON events(type, ts);
CREATE TABLE IF NOT EXISTS daily_active (
    day TEXT NOT NULL,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    PRIMARY KEY (day, user_id)
);
"""


def _columns(conn, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def _backup(conn: sqlite3.Connection, name: str) -> None:
    """Consistent copy (includes WAL contents), unlike a plain file copy."""
    dest = sqlite3.connect(DB_PATH.with_name(name))
    try:
        conn.backup(dest)
    finally:
        dest.close()


def _migrate_v1(conn: sqlite3.Connection) -> None:
    """v1 had username/password users. Keep their libraries, park credentials in
    legacy_accounts so the owner can claim them after signing in with a social provider."""
    _backup(conn, "vault.db.bak-v1")
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.executescript(
        """
        BEGIN;
        CREATE TABLE legacy_accounts (username TEXT PRIMARY KEY COLLATE NOCASE, pw_hash TEXT NOT NULL,
                                      user_id INTEGER NOT NULL);
        INSERT INTO legacy_accounts (username, pw_hash, user_id) SELECT username, pw_hash, id FROM users;
        CREATE TABLE users_new (id INTEGER PRIMARY KEY, display_name TEXT NOT NULL, email TEXT,
                                has_avatar INTEGER NOT NULL DEFAULT 0, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
        INSERT INTO users_new (id, display_name, created_at) SELECT id, username, created_at FROM users;
        DROP TABLE users;
        ALTER TABLE users_new RENAME TO users;
        DROP TABLE IF EXISTS sessions;
        ALTER TABLE videos ADD COLUMN favorite INTEGER NOT NULL DEFAULT 0;
        ALTER TABLE videos ADD COLUMN note TEXT NOT NULL DEFAULT '';
        ALTER TABLE videos ADD COLUMN posted_at TEXT;
        CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
        COMMIT;
        """
    )
    conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('legacy_migrated_at', ?)", (str(int(time.time())),))
    conn.commit()


def _migrate_v2(conn: sqlite3.Connection) -> None:
    """v2 -> v3: AUTOINCREMENT ids for users/videos (no id reuse) and videos.uploader_name."""
    _backup(conn, "vault.db.bak-v2")
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.executescript(
        """
        BEGIN;
        CREATE TABLE users_new (id INTEGER PRIMARY KEY AUTOINCREMENT, display_name TEXT NOT NULL, email TEXT,
                                has_avatar INTEGER NOT NULL DEFAULT 0, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
        INSERT INTO users_new (id, display_name, email, has_avatar, created_at)
            SELECT id, display_name, email, has_avatar, created_at FROM users;
        DROP TABLE users;
        ALTER TABLE users_new RENAME TO users;
        CREATE TABLE videos_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            source_url TEXT NOT NULL, title TEXT, uploader TEXT, uploader_name TEXT, caption TEXT, hashtags TEXT,
            duration REAL, category TEXT NOT NULL DEFAULT 'Other', has_thumb INTEGER NOT NULL DEFAULT 0,
            downloaded_at TEXT DEFAULT CURRENT_TIMESTAMP, favorite INTEGER NOT NULL DEFAULT 0,
            note TEXT NOT NULL DEFAULT '', posted_at TEXT, UNIQUE(user_id, source_url));
        INSERT INTO videos_new (id, user_id, source_url, title, uploader, caption, hashtags, duration, category,
                                has_thumb, downloaded_at, favorite, note, posted_at)
            SELECT id, user_id, source_url, title, uploader, caption, hashtags, duration, category,
                   has_thumb, downloaded_at, favorite, note, posted_at FROM videos;
        DROP TABLE videos;
        ALTER TABLE videos_new RENAME TO videos;
        COMMIT;
        """
    )
    problems = conn.execute("PRAGMA foreign_key_check").fetchall()
    conn.execute("PRAGMA foreign_keys = ON")
    if problems:
        raise RuntimeError(f"Migration left broken references: {problems[:5]}")


def init_db() -> None:
    for d in (DATA_DIR, THUMB_DIR, AVATAR_DIR):
        d.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        existing = bool(_columns(conn, "users"))
        if existing and version < 2 and "pw_hash" in _columns(conn, "users"):
            _migrate_v1(conn)
            version = 2
        if existing and version < 3:
            _migrate_v2(conn)
        conn.executescript(SCHEMA)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.commit()
    finally:
        conn.close()


@contextmanager
def connect():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def get_meta(key: str) -> str | None:
    with connect() as c:
        row = c.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None
