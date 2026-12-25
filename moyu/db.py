"""SQLite persistence layer preserving full schema compatibility."""

from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
    name TEXT PRIMARY KEY,
    salt BLOB,
    verifier BLOB,
    admin INTEGER,
    editor INTEGER,
    active INTEGER,
    local_roots TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS history(
    owner TEXT,
    path TEXT,
    login TEXT,
    pw BLOB,
    stamp REAL,
    PRIMARY KEY(owner, path, login)
);
CREATE TABLE IF NOT EXISTS shelves(
    owner TEXT,
    name TEXT,
    PRIMARY KEY(owner, name)
);
CREATE TABLE IF NOT EXISTS catalog(
    owner TEXT,
    book TEXT,
    shelf TEXT,
    author TEXT,
    intro TEXT,
    tags TEXT,
    title TEXT DEFAULT '',
    lang TEXT DEFAULT '',
    favorite INTEGER DEFAULT 0,
    PRIMARY KEY(owner, book)
);
CREATE TABLE IF NOT EXISTS bookmarks(
    owner TEXT,
    book TEXT,
    page INTEGER,
    note TEXT DEFAULT '',
    stamp REAL,
    PRIMARY KEY(owner, book, page)
);
CREATE TABLE IF NOT EXISTS progress(
    owner TEXT,
    item TEXT,
    page INTEGER,
    stamp REAL,
    PRIMARY KEY(owner, item)
);
CREATE TABLE IF NOT EXISTS settings(
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS translations(
    book TEXT,
    page INTEGER,
    target_lang TEXT,
    blocks TEXT,
    stamp REAL,
    PRIMARY KEY(book, page, target_lang)
);
CREATE TABLE IF NOT EXISTS audit_log(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    stamp REAL,
    user TEXT,
    ip TEXT,
    event TEXT,
    detail TEXT DEFAULT ''
);
"""


def _safe_chmod(path: Path, mode: int) -> None:
    if os.name == "posix":
        try:
            path.chmod(mode)
        except OSError:
            pass


class Database:
    """Thin wrapper around the SQLite connection, schema init, and migrations."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        _safe_chmod(self.state_dir, 0o700)

        self.path = self.state_dir / "users.sqlite3"
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA busy_timeout=5000;")
        self.conn.executescript(SCHEMA)
        self._migrate()
        _safe_chmod(self.path, 0o600)

    def _migrate(self) -> None:
        user_cols = {
            row["name"] for row in self.conn.execute("PRAGMA table_info(users)")
        }
        cols = {
            row["name"] for row in self.conn.execute("PRAGMA table_info(catalog)")
        }
        with self.conn:
            if "local_roots" not in user_cols:
                self.conn.execute("ALTER TABLE users ADD COLUMN local_roots TEXT DEFAULT ''")
            if "title" not in cols:
                self.conn.execute("ALTER TABLE catalog ADD COLUMN title TEXT DEFAULT ''")
            if "lang" not in cols:
                self.conn.execute("ALTER TABLE catalog ADD COLUMN lang TEXT DEFAULT ''")
            if "favorite" not in cols:
                self.conn.execute("ALTER TABLE catalog ADD COLUMN favorite INTEGER DEFAULT 0")

    def execute(self, sql: str, params: tuple | list = ()) -> sqlite3.Cursor:
        return self.conn.execute(sql, params)

    def get_setting(self, key: str, default: str = "") -> str:
        row = self.conn.execute(
            "SELECT value FROM settings WHERE key = ?", (key,)
        ).fetchone()
        return row[0] if row and row[0] is not None else default

    def set_setting(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO settings VALUES(?, ?)", (key, value)
        )
        self.conn.commit()

    def delete_setting(self, key: str) -> None:
        self.conn.execute("DELETE FROM settings WHERE key = ?", (key,))
        self.conn.commit()

    def add_audit(self, user: str, ip: str, event: str, detail: str = "") -> None:
        self.conn.execute(
            "INSERT INTO audit_log(stamp, user, ip, event, detail) VALUES(?, ?, ?, ?, ?)",
            (time.time(), user[:64], ip[:64], event[:64], detail[:240]),
        )
        # Keep only the latest 500 entries to bound DB growth
        self.conn.execute(
            "DELETE FROM audit_log WHERE id NOT IN ("
            "SELECT id FROM audit_log ORDER BY id DESC LIMIT 500)"
        )
        self.conn.commit()

    def list_audit(self, limit: int = 50) -> list[dict[str, object]]:
        rows = self.conn.execute(
            "SELECT stamp, user, ip, event, detail FROM audit_log ORDER BY id DESC LIMIT ?",
            (max(1, min(limit, 200)),),
        )
        return [
            {
                "time": int(row["stamp"] * 1000),
                "user": row["user"],
                "ip": row["ip"],
                "event": row["event"],
                "detail": row["detail"],
            }
            for row in rows
        ]

    def commit(self) -> None:
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()
