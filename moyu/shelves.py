"""Per-user comic shelves, metadata catalog, favorites, bookmarks, progress, and thumbnails."""

from __future__ import annotations

import asyncio
import io
import json
import time
from collections import OrderedDict
from typing import Any

from aiohttp import web
from PIL import Image, ImageOps

from moyu.accounts import fail
from moyu.db import Database
from moyu.library import BookEntry, Library

Image.MAX_IMAGE_PIXELS = 45_000_000

MAX_SHELVES = 128
MAX_TAGS = 20
MAX_TAG_LEN = 24
MAX_BATCH_KEYS = 500
THUMB_CACHE_SIZE = 120
THUMB_SIZE = (320, 450)
THUMB_QUALITY = 81


def _resize_image(lib: Library, book: BookEntry, page: int) -> bytes:
    raw = lib.read_page_bytes(book, page)
    with Image.open(io.BytesIO(raw)) as im:
        if im.width * im.height > 45_000_000:
            raise ValueError("图片像素过大。")
        im.thumbnail(THUMB_SIZE)
        buf = io.BytesIO()
        ImageOps.exif_transpose(im).convert("RGB").save(
            buf, "JPEG", quality=THUMB_QUALITY
        )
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


class ShelfService:
    """Manages per-user shelves, catalog entries, favorites, bookmarks, progress, and thumbnails."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self.workers = asyncio.Semaphore(2)

    def names(self, owner: str) -> list[str]:
        rows = self.db.execute(
            "SELECT name FROM shelves WHERE owner = ? ORDER BY rowid", (owner,)
        )
        return [row[0] for row in rows]

    def lookup(self, owner: str, items: list[list[Any]]) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        keys = [item[0] for item in items if item[2]]
        for idx in range(0, len(keys), 400):
            batch = keys[idx : idx + 400]
            placeholders = ",".join("?" for _ in batch)
            sql = (
                f"SELECT * FROM catalog WHERE owner = ? AND book IN ({placeholders})"
            )
            for row in self.db.execute(sql, [owner, *batch]):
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

    def _upsert_meta(self, owner: str, key: str, meta: dict[str, Any]) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO catalog("
            "owner, book, shelf, author, intro, tags, title, lang, favorite"
            ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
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
            ),
        )

    def get_progress(self, owner: str) -> dict[str, dict[str, int]]:
        rows = self.db.execute(
            "SELECT item, page, stamp FROM progress WHERE owner = ?", (owner,)
        )
        return {
            row["item"]: {"page": int(row["page"]), "time": int(row["stamp"] * 1000)}
            for row in rows
        }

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
                self.db.execute(
                    "INSERT OR REPLACE INTO bookmarks VALUES(?, ?, ?, ?, ?)",
                    (owner, key, page, note, time.time()),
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

        with self.db.conn:
            existing = self.db.execute(
                "SELECT stamp FROM progress WHERE owner = ? AND item = ?",
                (owner, key),
            ).fetchone()
            if existing is None or stamp >= existing["stamp"]:
                self.db.execute(
                    "INSERT OR REPLACE INTO progress VALUES(?, ?, ?, ?)",
                    (owner, key, page, stamp),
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
            action = field("action", 12)
            name = field("name", 32)
            old = field("old", 32)
            current = self.names(owner)
            touched_keys: list[str] = []

            if action in ("create", "rename"):
                if not name or name in current:
                    return fail("请使用未重复的书架名。")
                if action == "create" and len(current) >= MAX_SHELVES:
                    return fail("最多可建 128 个书架。")
            if action in ("rename", "remove") and old not in current:
                return fail("书架不存在，请刷新。")

            with self.db.conn:
                if action == "create":
                    self.db.execute("INSERT INTO shelves VALUES(?, ?)", (owner, name))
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
                    if key not in lib.books:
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
                    )
                    touched_keys = [key]
                elif action == "favorite":
                    key = field("key", 24)
                    if key not in lib.books:
                        return fail("书目已变化，请刷新。", 404)
                    existing = self._get_existing_row(owner, key)
                    new_fav = (
                        bool(payload["favorite"])
                        if "favorite" in payload
                        else not existing["favorite"]
                    )
                    existing["favorite"] = new_fav
                    self._upsert_meta(owner, key, existing)
                    touched_keys = [key]
                elif action == "batch":
                    raw_keys = payload.get("keys")
                    if (
                        not isinstance(raw_keys, list)
                        or not 1 <= len(raw_keys) <= MAX_BATCH_KEYS
                        or any(not isinstance(k, str) or k not in lib.books for k in raw_keys)
                    ):
                        return fail("请选择有效的漫画书目。")
                    op = field("op", 16)
                    keys = list(dict.fromkeys(raw_keys))
                    if op == "shelf":
                        if name and name not in current:
                            return fail("请重新选择书架。")
                        for k in keys:
                            m = self._get_existing_row(owner, k)
                            m["shelf"] = name
                            self._upsert_meta(owner, k, m)
                    elif op == "add_tags":
                        try:
                            new_tags = validate_tags(payload.get("tags", []))
                        except ValueError:
                            return fail("最多 20 个标签，每个不超过 24 字。")
                        for k in keys:
                            m = self._get_existing_row(owner, k)
                            merged = list(dict.fromkeys([*m["tags"], *new_tags]))[:MAX_TAGS]
                            m["tags"] = merged
                            self._upsert_meta(owner, k, m)
                    elif op == "favorite":
                        fav_val = bool(payload.get("favorite", True))
                        for k in keys:
                            m = self._get_existing_row(owner, k)
                            m["favorite"] = fav_val
                            self._upsert_meta(owner, k, m)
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
                            self._upsert_meta(owner, k, m)
                    else:
                        return fail("未知的批量操作。")
                    touched_keys = keys
                else:
                    return fail("未知操作。")

            meta = (
                self.lookup(owner, [[k, "", 1] for k in touched_keys])
                if touched_keys
                else {}
            )
            return web.json_response({"shelves": self.names(owner), "meta": meta})
        except ValueError:
            return fail("请检查书目资料和书架名称的长度。")

    async def handle_thumb(self, request: web.Request) -> web.Response:
        lib: Library = request["lib"]
        key = request.match_info["key"]
        page = int(request.match_info["page"])
        book = lib.books.get(key)
        if book is None or not 1 <= page <= len(book.files):
            raise web.HTTPNotFound()

        if not hasattr(lib, "thumbs"):
            lib.thumbs = OrderedDict()
        cache = lib.thumbs
        cache_key = (key, page)

        async with self.workers:
            if cache_key not in cache:
                try:
                    cache[cache_key] = await asyncio.to_thread(
                        _resize_image, lib, book, page
                    )
                except Exception as exc:
                    raise web.HTTPNotFound() from exc
                if len(cache) > THUMB_CACHE_SIZE:
                    cache.popitem(last=False)
            cache.move_to_end(cache_key)
            return web.Response(body=cache[cache_key], content_type="image/jpeg")

    async def handle_export(self, request: web.Request) -> web.Response:
        owner = request["u"]["name"]
        catalog_rows = self.db.execute(
            "SELECT book, shelf, author, intro, tags, title, lang, favorite FROM catalog WHERE owner = ?",
            (owner,),
        )
        bookmarks_rows = self.db.execute(
            "SELECT book, page, note, stamp FROM bookmarks WHERE owner = ?", (owner,)
        )
        payload = {
            "version": 1,
            "shelves": self.names(owner),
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
                }
                for r in catalog_rows
            ],
            "progress": self.get_progress(owner),
            "bookmarks": [
                {
                    "book": r["book"],
                    "page": int(r["page"]),
                    "note": r["note"] or "",
                    "time": int(r["stamp"] * 1000),
                }
                for r in bookmarks_rows
            ],
        }
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        return web.Response(
            body=body,
            content_type="application/json",
            headers={
                "Content-Disposition": f'attachment; filename="moyu-{owner}-backup.json"'
            },
        )

    async def handle_import(self, request: web.Request) -> web.Response:
        owner = request["u"]["name"]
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
                        "INSERT OR IGNORE INTO shelves VALUES(?, ?)", (owner, name.strip())
                    )
                    imported["shelves"] += cur.rowcount

            for entry in payload.get("catalog", []):
                if not isinstance(entry, dict):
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
                )
                imported["catalog"] += 1

            raw_prog = payload.get("progress", {})
            if isinstance(raw_prog, dict):
                for item_key, info in raw_prog.items():
                    if not isinstance(item_key, str) or not isinstance(info, dict):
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
                                "INSERT OR REPLACE INTO progress VALUES(?, ?, ?, ?)",
                                (owner, item_key[:64], pg, ts or time.time()),
                            )
                            imported["progress"] += 1

            for bm in payload.get("bookmarks", []):
                if not isinstance(bm, dict):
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
                        "INSERT OR REPLACE INTO bookmarks VALUES(?, ?, ?, ?, ?)",
                        (owner, book_key, pg, str(bm.get("note", ""))[:120], ts or time.time()),
                    )
                    imported["bookmarks"] += 1

        return web.json_response({"ok": True, "imported": imported})
