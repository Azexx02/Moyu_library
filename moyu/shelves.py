"""Per-user comic shelves, metadata catalog, favorites, bookmarks, progress, and thumbnails."""

from __future__ import annotations

import asyncio
import io
import json
import os
import re
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any

from aiohttp import web
from PIL import Image, ImageOps, features

from moyu.accounts import fail
from moyu.db import Database
from moyu.library import BookEntry, Library

Image.MAX_IMAGE_PIXELS = 45_000_000

MAX_SHELVES = 128
MAX_TAGS = 20
MAX_TAG_LEN = 24
MAX_BATCH_KEYS = 500
THUMB_CACHE_SIZE = 400
THUMB_COVER_SIZE = (420, 600)
THUMB_SIZE = (320, 450)
THUMB_QUALITY = 80
DISK_THUMB_MAX_FILES = 2000

_HAS_WEBP = bool(features.check("webp"))
_THUMB_EXT = "webp" if _HAS_WEBP else "jpg"
_THUMB_MIME = "image/webp" if _HAS_WEBP else "image/jpeg"
_SAFE_BOOK_KEY_RE = re.compile(r"^[a-f0-9]{16,64}$")


def _resize_image(lib: Library, book: BookEntry, page: int) -> bytes:
    try:
        raw = lib.read_page_bytes(book, page)
    except Exception:
        if page == 0:
            raw = lib.read_page_bytes(book, 1)
        else:
            raise
    target_size = THUMB_COVER_SIZE if page == 0 else THUMB_SIZE
    with Image.open(io.BytesIO(raw)) as im:
        if im.width * im.height > 45_000_000:
            raise ValueError("图片像素过大。")
        im = ImageOps.exif_transpose(im)
        im.thumbnail(target_size)
        buf = io.BytesIO()
        rgb = im.convert("RGB")
        if _HAS_WEBP:
            rgb.save(buf, "WEBP", quality=THUMB_QUALITY, method=1)
        else:
            rgb.save(buf, "JPEG", quality=THUMB_QUALITY)
        return buf.getvalue()


def _row_to_meta(row: Any) -> dict[str, Any]:
    row_keys = row.keys()
    return {
        "shelf": row["shelf"],
        "author": row["author"],
        "intro": row["intro"],
        "tags": json.loads(row["tags"]),
        "title": row["title"] if "title" in row_keys and row["title"] else "",
        "lang": row["lang"] if "lang" in row_keys and row["lang"] else "",
        "favorite": bool(row["favorite"]) if "favorite" in row_keys and row["favorite"] else False,
    }


def _is_private_lib(request: web.Request) -> bool:
    session = request["a"]
    return bool(session.get("private_mode") and session.get("lib_private"))


def _can_see_private_shelves(request: web.Request) -> bool:
    session = request["a"]
    if not session.get("private_mode"):
        return False
    return bool(session.get("lib_private") or session.get("library_id") == "virtual:all")


def _has_item(lib: Any, key: str) -> bool:
    return key in lib.books or key in lib.docs


def _is_key_private_in_session(request: web.Request, key: str) -> bool:
    session = request["a"]
    if not session.get("private_mode"):
        return False
    lib = request.get("lib")
    return bool(session.get("lib_private") or (lib is not None and lib.is_key_private(key)))


class ShelfService:
    """Manages per-user shelves, catalog entries, favorites, bookmarks, progress, and thumbnails."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self.workers = asyncio.Semaphore(6)
        self._inflight_thumbs: dict[tuple[int, str, int], asyncio.Future[bytes]] = {}
        self._disk_thumb_dir: Path | None = (
            db.state_dir / "thumb_cache" if hasattr(db, "state_dir") else None
        )
        self._priv_items_cache: dict[str, set[str]] = {}
        self._disk_thumb_writes = 0

    def _disk_thumb_path(self, key: str, page: int) -> Path | None:
        if page != 0 or self._disk_thumb_dir is None:
            return None
        if not _SAFE_BOOK_KEY_RE.fullmatch(key):
            return None
        return self._disk_thumb_dir / f"{key}.{_THUMB_EXT}"

    def _read_disk_thumb(self, key: str, page: int) -> bytes | None:
        p = self._disk_thumb_path(key, page)
        if p is None:
            return None
        try:
            if p.is_file():
                return p.read_bytes()
        except OSError:
            pass
        return None

    def _write_disk_thumb(self, key: str, page: int, data: bytes) -> None:
        p = self._disk_thumb_path(key, page)
        if p is None or self._disk_thumb_dir is None:
            return
        try:
            self._disk_thumb_dir.mkdir(parents=True, exist_ok=True)
            tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
            tmp.write_bytes(data)
            os.replace(tmp, p)
            self._disk_thumb_writes += 1
            if self._disk_thumb_writes >= 100:
                self._disk_thumb_writes = 0
                files = [
                    f for f in self._disk_thumb_dir.iterdir()
                    if f.is_file() and not f.name.startswith(".")
                ]
                if len(files) > DISK_THUMB_MAX_FILES:
                    files.sort(key=lambda f: f.stat().st_mtime)
                    for old_f in files[:200]:
                        old_f.unlink(missing_ok=True)
        except OSError:
            pass

    def names(self, owner: str, include_private: bool = False) -> list[str]:
        if include_private:
            rows = self.db.execute(
                "SELECT name FROM shelves WHERE owner = ? ORDER BY rowid", (owner,)
            )
        else:
            rows = self.db.execute(
                "SELECT name FROM shelves WHERE owner = ? AND COALESCE(is_private, 0) = 0 "
                "ORDER BY rowid",
                (owner,),
            )
        return [row[0] for row in rows]

    def lookup(
        self,
        owner: str,
        items: list[list[Any]],
        include_private: bool = False,
        extra_private_keys: set[str] | None = None,
    ) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        keys = [item[0] for item in items]
        extra = set(extra_private_keys) if (not include_private and extra_private_keys) else set()
        for idx in range(0, len(keys), 400):
            batch = keys[idx : idx + 400]
            placeholders = ",".join("?" for _ in batch)
            if include_private:
                sql = (
                    f"SELECT * FROM catalog WHERE owner = ? "
                    f"AND book IN ({placeholders})"
                )
                params: list[Any] = [owner, *batch]
            elif extra:
                extra_ph = ",".join("?" for _ in extra)
                sql = (
                    f"SELECT * FROM catalog WHERE owner = ? "
                    f"AND (COALESCE(is_private, 0) = 0 OR book IN ({extra_ph})) "
                    f"AND book IN ({placeholders})"
                )
                params = [owner, *extra, *batch]
            else:
                sql = (
                    f"SELECT * FROM catalog WHERE owner = ? "
                    f"AND COALESCE(is_private, 0) = 0 "
                    f"AND book IN ({placeholders})"
                )
                params = [owner, *batch]
            for row in self.db.execute(sql, params):
                result[row["book"]] = _row_to_meta(row)
        return result

    def _get_existing_row(self, owner: str, key: str) -> dict[str, Any]:
        row = self.db.execute(
            "SELECT * FROM catalog WHERE owner = ? AND book = ?", (owner, key)
        ).fetchone()
        if row:
            return _row_to_meta(row)
        return {
            "shelf": "",
            "author": "",
            "intro": "",
            "tags": [],
            "title": "",
            "lang": "",
            "favorite": False,
        }

    def _upsert_meta(
        self,
        owner: str,
        key: str,
        meta: dict[str, Any],
        is_private: int | None = None,
    ) -> None:
        if is_private is None:
            existing = self.db.execute(
                "SELECT COALESCE(is_private, 0) FROM catalog WHERE owner = ? AND book = ?",
                (owner, key),
            ).fetchone()
            priv_val = int(existing[0]) if existing else 0
        else:
            existing = self.db.execute(
                "SELECT COALESCE(is_private, 0) FROM catalog WHERE owner = ? AND book = ?",
                (owner, key),
            ).fetchone()
            priv_val = max(int(bool(is_private)), int(existing[0]) if existing else 0)
        self.db.execute(
            "INSERT OR REPLACE INTO catalog("
            "owner, book, shelf, author, intro, tags, title, lang, favorite, is_private"
            ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                owner,
                key,
                meta["shelf"],
                meta["author"],
                meta["intro"],
                json.dumps(meta["tags"]),
                meta["title"],
                meta["lang"],
                int(bool(meta["favorite"])),
                priv_val,
            ),
        )

    def get_progress(
        self,
        owner: str,
        include_private: bool = False,
        extra_private_keys: set[str] | None = None,
    ) -> dict[str, dict[str, int]]:
        extra = set(extra_private_keys) if (not include_private and extra_private_keys) else set()
        if include_private:
            rows = self.db.execute(
                "SELECT item, page, stamp FROM progress WHERE owner = ?", (owner,)
            )
        elif extra:
            extra_ph = ",".join("?" for _ in extra)
            rows = self.db.execute(
                "SELECT item, page, stamp FROM progress "
                f"WHERE owner = ? AND (COALESCE(is_private, 0) = 0 OR item IN ({extra_ph}))",
                [owner, *extra],
            )
        else:
            rows = self.db.execute(
                "SELECT item, page, stamp FROM progress "
                "WHERE owner = ? AND COALESCE(is_private, 0) = 0",
                (owner,),
            )
        return {
            row["item"]: {"page": int(row["page"]), "time": int(row["stamp"] * 1000)}
            for row in rows
        }

    def private_progress_keys(self, owner: str) -> set[str]:
        rows = self.db.execute(
            "SELECT item FROM progress WHERE owner = ? AND COALESCE(is_private, 0) = 1",
            (owner,),
        )
        return {row[0] for row in rows}

    def private_item_keys(self, owner: str) -> set[str]:
        cached = self._priv_items_cache.get(owner)
        if cached is not None:
            return set(cached)
        rows = self.db.execute(
            "SELECT item FROM private_items WHERE owner = ?", (owner,)
        )
        keys = {row[0] for row in rows}
        self._priv_items_cache[owner] = keys
        return set(keys)

    def is_item_private(self, owner: str, key: str) -> bool:
        cached = self._priv_items_cache.get(owner)
        if cached is not None:
            return key in cached
        return key in self.private_item_keys(owner)

    def set_items_private(
        self,
        owner: str,
        keys: list[str],
        is_private: bool,
        in_private_lib: bool = False,
    ) -> list[str]:
        now = time.time()
        with self.db.conn:
            for key in keys:
                if is_private:
                    self.db.execute(
                        "INSERT OR REPLACE INTO private_items(owner, item, stamp) VALUES(?, ?, ?)",
                        (owner, key, now),
                    )
                    self.db.execute(
                        "UPDATE catalog SET is_private = 1 WHERE owner = ? AND book = ?",
                        (owner, key),
                    )
                    self.db.execute(
                        "UPDATE progress SET is_private = 1 WHERE owner = ? AND item = ?",
                        (owner, key),
                    )
                    self.db.execute(
                        "UPDATE bookmarks SET is_private = 1 WHERE owner = ? AND book = ?",
                        (owner, key),
                    )
                else:
                    self.db.execute(
                        "DELETE FROM private_items WHERE owner = ? AND item = ?",
                        (owner, key),
                    )
                    if not in_private_lib:
                        self.db.execute(
                            "UPDATE catalog SET is_private = 0 WHERE owner = ? AND book = ?",
                            (owner, key),
                        )
                        self.db.execute(
                            "UPDATE progress SET is_private = 0 WHERE owner = ? AND item = ?",
                            (owner, key),
                        )
                        self.db.execute(
                            "UPDATE bookmarks SET is_private = 0 WHERE owner = ? AND book = ?",
                            (owner, key),
                        )
        self._priv_items_cache.pop(owner, None)
        return sorted(self.private_item_keys(owner))

    async def handle_private_items(self, request: web.Request) -> web.Response:
        owner = request["u"]["name"]
        try:
            payload = await request.json()
            if not isinstance(payload, dict):
                raise ValueError()
            raw_keys = payload.get("keys")
            if raw_keys is None and "key" in payload:
                raw_keys = [payload["key"]]
            if (
                not isinstance(raw_keys, list)
                or not 1 <= len(raw_keys) <= MAX_BATCH_KEYS
                or any(not isinstance(k, str) or not 1 <= len(k.strip()) <= 64 for k in raw_keys)
            ):
                raise ValueError("keys")
            keys = list(dict.fromkeys(k.strip() for k in raw_keys))
            make_private = bool(payload.get("private", True))
        except Exception:
            return fail("无效的独立空间参数。", 400)

        in_priv_mode = bool(request["a"].get("private_mode"))
        if make_private:
            if not (in_priv_mode or bool(request["u"]["private_verifier"])):
                return fail("请先在「管理中心 → 账号与数据」设置独立空间密码。", 403)
            lib = request.get("lib") or request["a"].get("lib")
            if bool(request["a"].get("lib_shared")) or (
                lib is not None and any(lib.is_key_shared(k) for k in keys)
            ):
                return fail("共享书库中的内容不能移入独立空间。", 400)
        elif not in_priv_mode:
            return fail("仅在独立空间登录后可移回普通空间。", 403)

        updated = self.set_items_private(
            owner,
            keys,
            make_private,
            in_private_lib=_is_private_lib(request),
        )
        return web.json_response(
            {
                "private_items": updated if in_priv_mode else [],
                "moved": len(keys),
            }
        )

    def list_bookmarks(self, owner: str, book_key: str) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT page, note, stamp FROM bookmarks WHERE owner = ? AND book = ? ORDER BY page ASC",
            (owner, book_key),
        )
        return [
            {"page": int(r["page"]), "note": r["note"] or "", "time": int(r["stamp"] * 1000)}
            for r in rows
        ]

    async def handle_bookmarks(self, request: web.Request) -> web.Response:
        owner = request["u"]["name"]
        lib: Library = request["lib"]
        key = request.match_info["key"]
        if not request["a"].get("private_mode") and self.is_item_private(owner, key):
            return fail("书目不存在。", 404)
        book = lib.books.get(key)
        if book is None:
            return fail("书目已变化，请刷新。", 404)

        if request.method == "GET":
            return web.json_response({"bookmarks": self.list_bookmarks(owner, key)})

        try:
            payload = await request.json()
            if not isinstance(payload, dict):
                raise ValueError()
            action = str(payload.get("action", "")).strip()
            page = payload.get("page")
            if isinstance(page, bool) or not isinstance(page, int) or not 1 <= page <= len(book.files):
                return fail("无效的书签页码。", 400)
            note = str(payload.get("note", "")).strip()
            if len(note) > 120 or "\x00" in note:
                return fail("书签备注不超过 120 字。", 400)
        except Exception:
            return fail("请求体必须是有效的 JSON 对象。", 400)

        with self.db.conn:
            if action == "add":
                priv_flag = int(
                    _is_key_private_in_session(request, key) or self.is_item_private(owner, key)
                )
                self.db.execute(
                    "INSERT OR REPLACE INTO bookmarks(owner, book, page, note, stamp, is_private) "
                    "VALUES(?, ?, ?, ?, ?, ?)",
                    (owner, key, page, note, time.time(), priv_flag),
                )
            elif action == "remove":
                self.db.execute(
                    "DELETE FROM bookmarks WHERE owner = ? AND book = ? AND page = ?",
                    (owner, key, page),
                )
            else:
                return fail("未知书签操作。", 400)

        return web.json_response({"bookmarks": self.list_bookmarks(owner, key)})

    async def handle_progress(self, request: web.Request) -> web.Response:
        owner = request["u"]["name"]
        try:
            payload = await request.json()
            if not isinstance(payload, dict):
                raise ValueError()
            key = payload.get("key")
            page = payload.get("page")
            if (
                not isinstance(key, str)
                or not 1 <= len(key) <= 64
                or isinstance(page, bool)
                or not isinstance(page, int)
                or page < 1
            ):
                raise ValueError()
            raw_time = payload.get("time")
            stamp = (
                float(raw_time) / 1000.0
                if isinstance(raw_time, (int, float)) and not isinstance(raw_time, bool) and raw_time > 0
                else time.time()
            )
        except Exception:
            return fail("无效的阅读进度参数。", 400)

        priv_flag = int(
            _is_key_private_in_session(request, key) or self.is_item_private(owner, key)
        )
        with self.db.conn:
            existing = self.db.execute(
                "SELECT stamp, COALESCE(is_private, 0) AS is_private FROM progress "
                "WHERE owner = ? AND item = ?",
                (owner, key),
            ).fetchone()
            if existing is None or stamp >= existing["stamp"]:
                keep_priv = max(priv_flag, int(existing["is_private"]) if existing else 0)
                self.db.execute(
                    "INSERT OR REPLACE INTO progress(owner, item, page, stamp, is_private) "
                    "VALUES(?, ?, ?, ?, ?)",
                    (owner, key, page, stamp, keep_priv),
                )
        return web.json_response({"ok": True})

    async def handle_update(self, request: web.Request) -> web.Response:
        owner = request["u"]["name"]
        lib: Library = request["lib"]
        try:
            payload = await request.json()
            if not isinstance(payload, dict):
                raise ValueError()
        except Exception:
            return fail("请求体必须是有效的 JSON 对象。", 400)

        def field(key: str, max_len: int) -> str:
            val = payload.get(key, "")
            if not isinstance(val, str) or len(val) > max_len or "\x00" in val:
                raise ValueError()
            return val.strip()

        def validate_tags(raw_tags: Any) -> list[str]:
            if (
                not isinstance(raw_tags, list)
                or len(raw_tags) > MAX_TAGS
                or any(
                    not isinstance(tag, str) or not 1 <= len(tag.strip()) <= MAX_TAG_LEN
                    for tag in raw_tags
                )
            ):
                raise ValueError("tags")
            return list(dict.fromkeys(tag.strip() for tag in raw_tags))

        try:
            is_priv_lib = _is_private_lib(request)
            can_priv_shelves = _can_see_private_shelves(request)
            priv_flag = int(is_priv_lib)
            action = field("action", 12)
            name = field("name", 32)
            old = field("old", 32)
            current = self.names(owner, include_private=can_priv_shelves)
            touched_keys: list[str] = []

            if action in ("create", "rename"):
                all_names = self.names(owner, include_private=True)
                if not name or name in all_names:
                    return fail("请使用未重复的书架名。")
                if action == "create" and len(all_names) >= MAX_SHELVES:
                    return fail("最多可建 128 个书架。")
            if action in ("rename", "remove") and old not in current:
                return fail("书架不存在，请刷新。")

            with self.db.conn:
                if action == "create":
                    self.db.execute(
                        "INSERT INTO shelves(owner, name, is_private) VALUES(?, ?, ?)",
                        (owner, name, priv_flag),
                    )
                elif action in ("remove", "rename"):
                    if action == "remove":
                        self.db.execute(
                            "DELETE FROM shelves WHERE owner = ? AND name = ?",
                            (owner, old),
                        )
                        name = ""
                    else:
                        self.db.execute(
                            "UPDATE shelves SET name = ? WHERE owner = ? AND name = ?",
                            (name, owner, old),
                        )
                    self.db.execute(
                        "UPDATE catalog SET shelf = ? WHERE owner = ? AND shelf = ?",
                        (name, owner, old),
                    )
                elif action == "save":
                    key = field("key", 24)
                    if not _has_item(lib, key):
                        return fail("书目已变化，请刷新。", 404)
                    if name and name not in current:
                        return fail("请重新选择书架。")
                    try:
                        deduped = validate_tags(payload.get("tags", []))
                    except ValueError:
                        return fail("最多 20 个标签，每个不超过 24 字。")
                    existing = self._get_existing_row(owner, key)
                    fav = (
                        bool(payload["favorite"])
                        if "favorite" in payload
                        else existing["favorite"]
                    )
                    self._upsert_meta(
                        owner,
                        key,
                        {
                            "shelf": name,
                            "author": field("author", 100),
                            "intro": field("intro", 1200),
                            "tags": deduped,
                            "title": field("title", 200),
                            "lang": field("lang", 32),
                            "favorite": fav,
                        },
                        is_private=int(
                            _is_key_private_in_session(request, key)
                            or self.is_item_private(owner, key)
                        ),
                    )
                    touched_keys = [key]
                elif action == "favorite":
                    key = field("key", 24)
                    if not _has_item(lib, key):
                        return fail("书目已变化，请刷新。", 404)
                    existing = self._get_existing_row(owner, key)
                    new_fav = (
                        bool(payload["favorite"])
                        if "favorite" in payload
                        else not existing["favorite"]
                    )
                    existing["favorite"] = new_fav
                    self._upsert_meta(
                        owner,
                        key,
                        existing,
                        is_private=int(
                            _is_key_private_in_session(request, key)
                            or self.is_item_private(owner, key)
                        ),
                    )
                    touched_keys = [key]
                elif action == "batch":
                    raw_keys = payload.get("keys")
                    if (
                        not isinstance(raw_keys, list)
                        or not 1 <= len(raw_keys) <= MAX_BATCH_KEYS
                        or any(not isinstance(k, str) or not _has_item(lib, k) for k in raw_keys)
                    ):
                        return fail("请选择有效的书目。")
                    op = field("op", 16)
                    keys = list(dict.fromkeys(raw_keys))
                    if op == "shelf":
                        if name and name not in current:
                            return fail("请重新选择书架。")
                        for k in keys:
                            m = self._get_existing_row(owner, k)
                            m["shelf"] = name
                            item_priv = int(
                                _is_key_private_in_session(request, k)
                                or self.is_item_private(owner, k)
                            )
                            self._upsert_meta(owner, k, m, is_private=item_priv)
                    elif op == "add_tags":
                        try:
                            new_tags = validate_tags(payload.get("tags", []))
                        except ValueError:
                            return fail("最多 20 个标签，每个不超过 24 字。")
                        for k in keys:
                            m = self._get_existing_row(owner, k)
                            merged = list(dict.fromkeys([*m["tags"], *new_tags]))[:MAX_TAGS]
                            m["tags"] = merged
                            item_priv = int(
                                _is_key_private_in_session(request, k)
                                or self.is_item_private(owner, k)
                            )
                            self._upsert_meta(owner, k, m, is_private=item_priv)
                    elif op == "favorite":
                        fav_val = bool(payload.get("favorite", True))
                        for k in keys:
                            m = self._get_existing_row(owner, k)
                            m["favorite"] = fav_val
                            item_priv = int(
                                _is_key_private_in_session(request, k)
                                or self.is_item_private(owner, k)
                            )
                            self._upsert_meta(owner, k, m, is_private=item_priv)
                    elif op == "auto_meta":
                        overwrite = bool(payload.get("overwrite", False))
                        for k in keys:
                            parsed = lib.parsed.get(k) or {}
                            m = self._get_existing_row(owner, k)
                            if overwrite or not m["title"]:
                                m["title"] = parsed.get("title", m["title"])
                            if overwrite or not m["author"]:
                                m["author"] = parsed.get("author", m["author"])
                            if overwrite or not m["lang"]:
                                m["lang"] = parsed.get("lang", m["lang"])
                            if parsed.get("intro") and (overwrite or not m["intro"]):
                                m["intro"] = parsed["intro"]
                            if parsed.get("tags") and (overwrite or not m["tags"]):
                                m["tags"] = list(dict.fromkeys([*m["tags"], *parsed["tags"]]))[:MAX_TAGS]
                            item_priv = int(
                                _is_key_private_in_session(request, k)
                                or self.is_item_private(owner, k)
                            )
                            self._upsert_meta(owner, k, m, is_private=item_priv)
                    else:
                        return fail("未知的批量操作。")
                    touched_keys = keys
                else:
                    return fail("未知操作。")

            meta = (
                self.lookup(
                    owner,
                    [[k, "", 1] for k in touched_keys],
                    include_private=bool(request["a"].get("private_mode")),
                )
                if touched_keys
                else {}
            )
            return web.json_response(
                {"shelves": self.names(owner, include_private=can_priv_shelves), "meta": meta}
            )
        except ValueError:
            return fail("请检查书目资料和书架名称的长度。")

    async def handle_thumb(self, request: web.Request) -> web.Response:
        lib: Library = request["lib"]
        key = request.match_info["key"]
        if not request["a"].get("private_mode") and self.is_item_private(
            request["u"]["name"], key
        ):
            raise web.HTTPNotFound()
        page = int(request.match_info["page"])
        book = lib.books.get(key)
        if book is None or not 0 <= page <= len(book.files):
            raise web.HTTPNotFound()

        if not hasattr(lib, "thumbs"):
            lib.thumbs = OrderedDict()
        cache = lib.thumbs
        cache_key = (key, page)
        private_mode = bool(request["a"].get("private_mode"))
        is_priv_item = bool(
            private_mode
            or request["a"].get("lib_private")
            or lib.is_key_private(key)
            or self.is_item_private(request["u"]["name"], key)
        )

        data = cache.get(cache_key)
        if data is not None:
            cache.move_to_end(cache_key)
        elif not is_priv_item and page == 0:
            disk_data = await asyncio.to_thread(self._read_disk_thumb, key, page)
            if disk_data is not None:
                cache[cache_key] = disk_data
                cache.move_to_end(cache_key)
                if len(cache) > THUMB_CACHE_SIZE:
                    cache.popitem(last=False)
                data = disk_data

        if data is None:
            flight_key = (id(lib), key, page)
            fut = self._inflight_thumbs.get(flight_key)
            if fut is None:
                loop = asyncio.get_running_loop()
                fut = loop.create_future()
                self._inflight_thumbs[flight_key] = fut
                try:
                    async with self.workers:
                        rendered = await asyncio.to_thread(_resize_image, lib, book, page)
                    cache[cache_key] = rendered
                    cache.move_to_end(cache_key)
                    if len(cache) > THUMB_CACHE_SIZE:
                        cache.popitem(last=False)
                    if not is_priv_item and page == 0:
                        await asyncio.to_thread(self._write_disk_thumb, key, page, rendered)
                    fut.set_result(rendered)
                except Exception as exc:
                    if not fut.done():
                        fut.set_exception(exc)
                    raise web.HTTPNotFound() from exc
                finally:
                    self._inflight_thumbs.pop(flight_key, None)
            try:
                data = await asyncio.shield(fut)
            except Exception as exc:
                raise web.HTTPNotFound() from exc

        if private_mode:
            return web.Response(
                body=data,
                content_type=_THUMB_MIME,
                headers={"Cache-Control": "no-store"},
            )
        etag = f'W/"t-{key}-{page}-{len(data)}"'
        if request.headers.get("If-None-Match") == etag:
            return web.Response(
                status=304,
                headers={"ETag": etag, "Cache-Control": "private, max-age=86400"},
            )
        return web.Response(
            body=data,
            content_type=_THUMB_MIME,
            headers={"ETag": etag, "Cache-Control": "private, max-age=86400"},
        )

    async def handle_export(self, request: web.Request) -> web.Response:
        owner = request["u"]["name"]
        include_private = (
            bool(request["a"].get("private_mode"))
            and request.query.get("include_private") == "1"
        )
        priv_clause = "" if include_private else " AND COALESCE(is_private, 0) = 0"
        catalog_rows = self.db.execute(
            "SELECT book, shelf, author, intro, tags, title, lang, favorite, "
            "COALESCE(is_private, 0) AS is_private FROM catalog "
            f"WHERE owner = ?{priv_clause}",
            (owner,),
        )
        bookmarks_rows = self.db.execute(
            "SELECT book, page, note, stamp, COALESCE(is_private, 0) AS is_private "
            f"FROM bookmarks WHERE owner = ?{priv_clause}",
            (owner,),
        )
        prog_rows = self.db.execute(
            "SELECT item, page, stamp, COALESCE(is_private, 0) AS is_private "
            f"FROM progress WHERE owner = ?{priv_clause}",
            (owner,),
        )
        lib_rows = self.db.execute(
            "SELECT name, protocol, path, login, COALESCE(is_private, 0) AS is_private "
            f"FROM libraries WHERE owner = ?{priv_clause} ORDER BY id ASC",
            (owner,),
        )
        normal_shelves = self.names(owner, include_private=False)
        payload: dict[str, Any] = {
            "version": 2,
            "includes_private": include_private,
            "shelves": normal_shelves,
            "catalog": [
                {
                    "book": r["book"],
                    "shelf": r["shelf"],
                    "author": r["author"],
                    "intro": r["intro"],
                    "tags": json.loads(r["tags"]),
                    "title": r["title"] or "",
                    "lang": r["lang"] or "",
                    "favorite": bool(r["favorite"]),
                    "is_private": bool(r["is_private"]),
                }
                for r in catalog_rows
            ],
            "progress": {
                r["item"]: {
                    "page": int(r["page"]),
                    "time": int(r["stamp"] * 1000),
                    "is_private": bool(r["is_private"]),
                }
                for r in prog_rows
            },
            "bookmarks": [
                {
                    "book": r["book"],
                    "page": int(r["page"]),
                    "note": r["note"] or "",
                    "time": int(r["stamp"] * 1000),
                    "is_private": bool(r["is_private"]),
                }
                for r in bookmarks_rows
            ],
            "libraries": [
                {
                    "name": r["name"],
                    "protocol": r["protocol"],
                    "path": r["path"],
                    "login": r["login"] or "",
                    "is_private": bool(r["is_private"]),
                }
                for r in lib_rows
            ],
        }
        if include_private:
            priv_shelf_rows = self.db.execute(
                "SELECT name FROM shelves WHERE owner = ? AND is_private = 1 ORDER BY rowid",
                (owner,),
            )
            payload["private_shelves"] = [r[0] for r in priv_shelf_rows]
            payload["private_items"] = sorted(self.private_item_keys(owner))
        safe_owner = re.sub(r"[^A-Za-z0-9._-]", "_", owner) or "user"
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        return web.Response(
            body=body,
            content_type="application/json",
            headers={
                "Content-Disposition": f'attachment; filename="moyu-{safe_owner}-backup.json"'
            },
        )

    async def handle_import(self, request: web.Request) -> web.Response:
        owner = request["u"]["name"]
        can_private = bool(request["a"].get("private_mode"))
        try:
            payload = await request.json()
            if not isinstance(payload, dict):
                raise ValueError("导入内容必须是 JSON 对象。")
        except Exception:
            return fail("导入内容必须是有效的 JSON。", 400)

        imported = {"shelves": 0, "catalog": 0, "progress": 0, "bookmarks": 0}
        with self.db.conn:
            for name in payload.get("shelves", [])[:MAX_SHELVES]:
                if isinstance(name, str) and 1 <= len(name.strip()) <= 32:
                    cur = self.db.execute(
                        "INSERT OR IGNORE INTO shelves(owner, name, is_private) VALUES(?, ?, 0)",
                        (owner, name.strip()),
                    )
                    imported["shelves"] += cur.rowcount
            if can_private:
                for name in payload.get("private_shelves", [])[:MAX_SHELVES]:
                    if isinstance(name, str) and 1 <= len(name.strip()) <= 32:
                        cur = self.db.execute(
                            "INSERT OR IGNORE INTO shelves(owner, name, is_private) VALUES(?, ?, 1)",
                            (owner, name.strip()),
                        )
                        imported["shelves"] += cur.rowcount
                for item_key in payload.get("private_items", []):
                    if isinstance(item_key, str) and 1 <= len(item_key.strip()) <= 64:
                        self.db.execute(
                            "INSERT OR IGNORE INTO private_items(owner, item, stamp) VALUES(?, ?, ?)",
                            (owner, item_key.strip(), time.time()),
                        )

            for entry in payload.get("catalog", []):
                if not isinstance(entry, dict):
                    continue
                entry_priv = bool(entry.get("is_private", False))
                if entry_priv and not can_private:
                    continue
                book_key = str(entry.get("book", "")).strip()
                if not 1 <= len(book_key) <= 24:
                    continue
                raw_tags = entry.get("tags", [])
                tags = (
                    list(
                        dict.fromkeys(
                            str(t).strip()
                            for t in raw_tags
                            if isinstance(t, str) and 1 <= len(t.strip()) <= MAX_TAG_LEN
                        )
                    )[:MAX_TAGS]
                    if isinstance(raw_tags, list)
                    else []
                )
                self._upsert_meta(
                    owner,
                    book_key,
                    {
                        "shelf": str(entry.get("shelf", "")).strip()[:32],
                        "author": str(entry.get("author", "")).strip()[:100],
                        "intro": str(entry.get("intro", "")).strip()[:1200],
                        "tags": tags,
                        "title": str(entry.get("title", "")).strip()[:200],
                        "lang": str(entry.get("lang", "")).strip()[:32],
                        "favorite": bool(entry.get("favorite", False)),
                    },
                    is_private=int(entry_priv),
                )
                imported["catalog"] += 1

            raw_prog = payload.get("progress", {})
            if isinstance(raw_prog, dict):
                for item_key, info in raw_prog.items():
                    if not isinstance(item_key, str) or not isinstance(info, dict):
                        continue
                    entry_priv = bool(info.get("is_private", False))
                    if entry_priv and not can_private:
                        continue
                    pg = info.get("page")
                    ts = float(info.get("time", 0)) / 1000.0
                    if isinstance(pg, int) and not isinstance(pg, bool) and pg >= 1:
                        existing = self.db.execute(
                            "SELECT stamp FROM progress WHERE owner = ? AND item = ?",
                            (owner, item_key[:64]),
                        ).fetchone()
                        if existing is None or ts >= existing["stamp"]:
                            self.db.execute(
                                "INSERT OR REPLACE INTO progress(owner, item, page, stamp, is_private) "
                                "VALUES(?, ?, ?, ?, ?)",
                                (owner, item_key[:64], pg, ts or time.time(), int(entry_priv)),
                            )
                            imported["progress"] += 1

            for bm in payload.get("bookmarks", []):
                if not isinstance(bm, dict):
                    continue
                entry_priv = bool(bm.get("is_private", False))
                if entry_priv and not can_private:
                    continue
                book_key = str(bm.get("book", "")).strip()
                pg = bm.get("page")
                if (
                    1 <= len(book_key) <= 24
                    and isinstance(pg, int)
                    and not isinstance(pg, bool)
                    and pg >= 1
                ):
                    ts = float(bm.get("time", 0)) / 1000.0
                    self.db.execute(
                        "INSERT OR REPLACE INTO bookmarks(owner, book, page, note, stamp, is_private) "
                        "VALUES(?, ?, ?, ?, ?, ?)",
                        (
                            owner,
                            book_key,
                            pg,
                            str(bm.get("note", ""))[:120],
                            ts or time.time(),
                            int(entry_priv),
                        ),
                    )
                    imported["bookmarks"] += 1

        self._priv_items_cache.pop(owner, None)
        return web.json_response({"ok": True, "imported": imported})
