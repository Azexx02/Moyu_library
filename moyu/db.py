"""SQLite persistence layer preserving full schema compatibility."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
    name TEXT PRIMARY KEY,
    salt BLOB,
    verifier BLOB,
    admin INTEGER,
    editor INTEGER,
    active INTEGER,
    local_roots TEXT DEFAULT '',
    private_salt BLOB DEFAULT NULL,
    private_verifier BLOB DEFAULT NULL,
    normal_key_by_pw BLOB DEFAULT NULL,
    normal_key_by_priv BLOB DEFAULT NULL
);
CREATE TABLE IF NOT EXISTS history(
    owner TEXT,
    path TEXT,
    login TEXT,
    pw BLOB,
    stamp REAL,
    is_private INTEGER DEFAULT 0,
    PRIMARY KEY(owner, path, login)
);
CREATE TABLE IF NOT EXISTS shelves(
    owner TEXT,
    name TEXT,
    is_private INTEGER DEFAULT 0,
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
    is_private INTEGER DEFAULT 0,
    PRIMARY KEY(owner, book)
);
CREATE TABLE IF NOT EXISTS bookmarks(
    owner TEXT,
    book TEXT,
    page INTEGER,
    note TEXT DEFAULT '',
    stamp REAL,
    is_private INTEGER DEFAULT 0,
    PRIMARY KEY(owner, book, page)
);
CREATE TABLE IF NOT EXISTS progress(
    owner TEXT,
    item TEXT,
    page INTEGER,
    stamp REAL,
    is_private INTEGER DEFAULT 0,
    PRIMARY KEY(owner, item)
);
CREATE TABLE IF NOT EXISTS private_items(
    owner TEXT,
    item TEXT,
    stamp REAL,
    PRIMARY KEY(owner, item)
);
CREATE TABLE IF NOT EXISTS libraries(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    protocol TEXT NOT NULL,
    path TEXT NOT NULL,
    login TEXT DEFAULT '',
    pw BLOB DEFAULT NULL,
    pw_scope TEXT DEFAULT '',
    owner TEXT DEFAULT '',
    allowed_users TEXT DEFAULT '',
    is_private INTEGER DEFAULT 0,
    created_by TEXT DEFAULT '',
    stamp REAL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS library_sources(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    library_id INTEGER NOT NULL,
    protocol TEXT NOT NULL,
    path TEXT NOT NULL,
    login TEXT DEFAULT '',
    pw BLOB DEFAULT NULL,
    pw_scope TEXT DEFAULT '',
    stamp REAL DEFAULT 0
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
CREATE TABLE IF NOT EXISTS library_index(
    source_root TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    stamp REAL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS archive_meta_cache(
    path TEXT PRIMARY KEY,
    mtime_ns INTEGER NOT NULL,
    size INTEGER NOT NULL,
    entry_json TEXT NOT NULL,
    parsed_json TEXT NOT NULL,
    stamp REAL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS book_variants(
    scope TEXT NOT NULL,
    book TEXT NOT NULL,
    lang TEXT NOT NULL,
    lang_slug TEXT NOT NULL,
    status TEXT NOT NULL,
    total_pages INTEGER DEFAULT 0,
    done_pages INTEGER DEFAULT 0,
    use_lama INTEGER DEFAULT 1,
    render_mode TEXT DEFAULT 'lama',
    is_private INTEGER DEFAULT 0,
    error TEXT DEFAULT '',
    created_at REAL DEFAULT 0,
    updated_at REAL DEFAULT 0,
    PRIMARY KEY(scope, book, lang)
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
        self._lock = threading.RLock()
        self._audit_writes = 0
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA synchronous=NORMAL;")
        self.conn.execute("PRAGMA busy_timeout=5000;")
        self.conn.execute("PRAGMA temp_store=MEMORY;")
        self.conn.execute("PRAGMA cache_size=-16000;")
        self.conn.execute("PRAGMA foreign_keys=ON;")
        self.conn.executescript(SCHEMA)
        self._migrate()
        _safe_chmod(self.path, 0o600)

    def _migrate(self) -> None:
        def table_cols(table: str) -> set[str]:
            return {
                row["name"] for row in self.conn.execute(f"PRAGMA table_info({table})")
            }

        user_cols = table_cols("users")
        history_cols = table_cols("history")
        shelf_cols = table_cols("shelves")
        catalog_cols = table_cols("catalog")
        bookmark_cols = table_cols("bookmarks")
        progress_cols = table_cols("progress")
        library_cols = table_cols("libraries")
        with self.conn:
            for col, ddl in (
                ("local_roots", "TEXT DEFAULT ''"),
                ("private_salt", "BLOB DEFAULT NULL"),
                ("private_verifier", "BLOB DEFAULT NULL"),
                ("normal_key_by_pw", "BLOB DEFAULT NULL"),
                ("normal_key_by_priv", "BLOB DEFAULT NULL"),
            ):
                if col not in user_cols:
                    self.conn.execute(f"ALTER TABLE users ADD COLUMN {col} {ddl}")
            if "is_private" not in history_cols:
                self.conn.execute("ALTER TABLE history ADD COLUMN is_private INTEGER DEFAULT 0")
            if "is_private" not in shelf_cols:
                self.conn.execute("ALTER TABLE shelves ADD COLUMN is_private INTEGER DEFAULT 0")
            for col, ddl in (
                ("title", "TEXT DEFAULT ''"),
                ("lang", "TEXT DEFAULT ''"),
                ("favorite", "INTEGER DEFAULT 0"),
                ("is_private", "INTEGER DEFAULT 0"),
            ):
                if col not in catalog_cols:
                    self.conn.execute(f"ALTER TABLE catalog ADD COLUMN {col} {ddl}")
            if "is_private" not in bookmark_cols:
                self.conn.execute("ALTER TABLE bookmarks ADD COLUMN is_private INTEGER DEFAULT 0")
            if "is_private" not in progress_cols:
                self.conn.execute("ALTER TABLE progress ADD COLUMN is_private INTEGER DEFAULT 0")
            variant_cols = table_cols("book_variants")
            if "render_mode" not in variant_cols:
                self.conn.execute(
                    "ALTER TABLE book_variants ADD COLUMN render_mode TEXT DEFAULT 'lama'"
                )
            for col, ddl in (
                ("login", "TEXT DEFAULT ''"),
                ("pw", "BLOB DEFAULT NULL"),
                ("pw_scope", "TEXT DEFAULT ''"),
                ("owner", "TEXT DEFAULT ''"),
                ("allowed_users", "TEXT DEFAULT ''"),
                ("is_private", "INTEGER DEFAULT 0"),
                ("created_by", "TEXT DEFAULT ''"),
                ("stamp", "REAL DEFAULT 0"),
            ):
                if col not in library_cols:
                    self.conn.execute(f"ALTER TABLE libraries ADD COLUMN {col} {ddl}")
            self.conn.execute(
                "INSERT INTO library_sources(library_id, protocol, path, login, pw, pw_scope, stamp) "
                "SELECT id, protocol, path, COALESCE(login, ''), pw, COALESCE(pw_scope, ''), COALESCE(stamp, 0) "
                "FROM libraries "
                "WHERE id NOT IN (SELECT DISTINCT library_id FROM library_sources)"
            )
            for idx_sql in (
                "CREATE INDEX IF NOT EXISTS idx_library_sources_lib ON library_sources(library_id)",
                "CREATE INDEX IF NOT EXISTS idx_libraries_owner_priv ON libraries(owner, is_private)",
                "CREATE INDEX IF NOT EXISTS idx_catalog_owner_shelf ON catalog(owner, shelf)",
                "CREATE INDEX IF NOT EXISTS idx_progress_owner_priv ON progress(owner, is_private)",
                "CREATE INDEX IF NOT EXISTS idx_audit_stamp ON audit_log(stamp DESC)",
            ):
                self.conn.execute(idx_sql)

    def execute(self, sql: str, params: tuple | list = ()) -> sqlite3.Cursor:
        with self._lock:
            return self.conn.execute(sql, params)

    def get_setting(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self.conn.execute(
                "SELECT value FROM settings WHERE key = ?", (key,)
            ).fetchone()
        return row[0] if row and row[0] is not None else default

    def set_setting(self, key: str, value: str) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO settings VALUES(?, ?)", (key, value)
            )
            self.conn.commit()

    def add_audit(self, user: str, ip: str, event: str, detail: str = "") -> None:
        with self._lock:
            self.conn.execute(
                "INSERT INTO audit_log(stamp, user, ip, event, detail) VALUES(?, ?, ?, ?, ?)",
                (time.time(), user[:64], ip[:64], event[:64], detail[:240]),
            )
            self._audit_writes += 1
            if self._audit_writes >= 50:
                self._audit_writes = 0
                self.conn.execute(
                    "DELETE FROM audit_log WHERE id NOT IN ("
                    "SELECT id FROM audit_log ORDER BY id DESC LIMIT 500)"
                )
            self.conn.commit()

    def list_audit(self, limit: int = 50) -> list[dict[str, object]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT stamp, user, ip, event, detail FROM audit_log ORDER BY id DESC LIMIT ?",
                (max(1, min(limit, 200)),),
            ).fetchall()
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

    def get_library_index(self, source_root: str) -> tuple[dict[str, Any], float] | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT payload, stamp FROM library_index WHERE source_root = ?",
                (source_root,),
            ).fetchone()
        if not row or not row[0]:
            return None
        try:
            data = json.loads(row[0])
            if isinstance(data, dict):
                return data, float(row[1] or 0.0)
        except (ValueError, TypeError):
            pass
        return None

    def save_library_index(self, source_root: str, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO library_index(source_root, payload, stamp) "
                "VALUES(?, ?, ?)",
                (source_root, raw, time.time()),
            )
            self.conn.commit()

    def get_archive_meta(
        self, path: str, mtime_ns: int, size: int
    ) -> tuple[dict[str, Any], dict[str, Any]] | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT mtime_ns, size, entry_json, parsed_json "
                "FROM archive_meta_cache WHERE path = ?",
                (path,),
            ).fetchone()
        if not row:
            return None
        if int(row[0]) != int(mtime_ns) or int(row[1]) != int(size):
            return None
        try:
            entry_d = json.loads(row[2])
            parsed_d = json.loads(row[3])
            if isinstance(entry_d, dict) and isinstance(parsed_d, dict):
                return entry_d, parsed_d
        except (ValueError, TypeError):
            pass
        return None

    def save_archive_meta(
        self,
        path: str,
        mtime_ns: int,
        size: int,
        entry_dict: dict[str, Any],
        parsed_dict: dict[str, Any],
    ) -> None:
        entry_raw = json.dumps(entry_dict, ensure_ascii=False, separators=(",", ":"))
        parsed_raw = json.dumps(parsed_dict, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO archive_meta_cache("
                "path, mtime_ns, size, entry_json, parsed_json, stamp"
                ") VALUES(?, ?, ?, ?, ?, ?)",
                (path, int(mtime_ns), int(size), entry_raw, parsed_raw, time.time()),
            )
            self.conn.commit()

    def commit(self) -> None:
        with self._lock:
            self.conn.commit()

    def close(self) -> None:
        with self._lock:
            self.conn.close()
