"""Sidecar multi-language baked comic variants with resumable full-page LaMa batch queue."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
import time
import urllib.parse
import zipfile
from collections import deque
from pathlib import Path
from typing import Any

from aiohttp import web

from moyu.accounts import fail
from moyu.archives import ALL_ARCHIVE_EXTS, open_path_archive
from moyu.db import Database
from moyu.library import (
    DEFAULT_MAX_IMAGE_BYTES,
    CompositeLibrary,
    Library,
    _is_valid_archive_image,
    detect_image_mime,
    natural_sort_key,
)
from moyu.translate import TranslationService
from moyu.typeset import render_translated_page

logger = logging.getLogger("moyu.variants")

_MIME_TO_EXT = {
    "webp": ".webp",
    "jpeg": ".jpg",
    "png": ".png",
    "gif": ".gif",
    "avif": ".avif",
    "bmp": ".bmp",
}
_EXT_TO_MIME = {
    ".webp": "webp",
    ".jpg": "jpeg",
    ".jpeg": "jpeg",
    ".png": "png",
    ".gif": "gif",
    ".avif": "avif",
    ".bmp": "bmp",
}
_UPLOAD_EXT_ORDER = (".webp", ".jpg", ".jpeg", ".png", ".gif", ".avif", ".bmp")
_VALID_RENDER_MODES = ("bubble", "lama", "uploaded")
_VALID_REBUILD_MODES = ("changed", "retypeset", "retranslate", "retranslate_bake")


def _blocks_equal(
    a: list[dict[str, Any]] | None, b: list[dict[str, Any]] | None
) -> bool:
    if a is None or b is None:
        return False
    return json.dumps(a, sort_keys=True, ensure_ascii=False) == json.dumps(
        b, sort_keys=True, ensure_ascii=False
    )

_SAFE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_SLUG_MAP: tuple[tuple[str, str], ...] = (
    ("繁", "zh-hant"),
    ("zh-tw", "zh-hant"),
    ("zh-hk", "zh-hant"),
    ("zh-hant", "zh-hant"),
    ("cht", "zh-hant"),
    ("中", "zh-hans"),
    ("zh-cn", "zh-hans"),
    ("zh-hans", "zh-hans"),
    ("chs", "zh-hans"),
    ("zh", "zh-hans"),
    ("英", "en"),
    ("english", "en"),
    ("en", "en"),
    ("日", "ja"),
    ("japanese", "ja"),
    ("ja", "ja"),
    ("jp", "ja"),
    ("韩", "ko"),
    ("韓", "ko"),
    ("korean", "ko"),
    ("ko", "ko"),
    ("kr", "ko"),
)


def lang_to_slug(lang: str) -> str:
    """Map a language label to a safe ASCII directory slug (zero path traversal)."""
    raw = lang.strip().lower()
    for token, slug in _SLUG_MAP:
        if token in raw if not token.isascii() else (raw == token or raw.startswith(token + "-")):
            return slug
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:10]
    return f"lang-{digest}"


def _scope_dir_name(scope: str) -> str:
    if scope == "shared":
        return "shared"
    digest = hashlib.sha256(scope.encode("utf-8")).hexdigest()[:16]
    return f"u-{digest}"


def _valid_book_key(key: str) -> bool:
    return bool(_SAFE_KEY_RE.match(key))


class BookVariantService:
    """Manages sidecar baked multi-language comics and the single-concurrency batch worker."""

    def __init__(
        self,
        db: Database,
        translator: TranslationService,
        state_dir: Path,
        *,
        max_upload_bytes: int = 256 * 1024 * 1024,
    ) -> None:
        self.db = db
        self.translator = translator
        self.max_upload_bytes = max(1, int(max_upload_bytes))
        self.root_dir = Path(state_dir) / "translated_books"
        self.root_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

        self._queue: deque[tuple[str, str, str]] = deque()
        self._job_handles: dict[tuple[str, str, str], tuple[Library, Any]] = {}
        self._job_flags: dict[tuple[str, str, str], dict[str, bool]] = {}
        self._paused: set[tuple[str, str, str]] = set()
        self._worker_task: asyncio.Task[None] | None = None

        # Mark stale running/queued jobs from a previous container restart as paused
        with self.db._lock:
            self.db.execute(
                "UPDATE book_variants SET status = 'paused', updated_at = ? "
                "WHERE status IN ('running', 'queued')",
                (time.time(),),
            )
            self.db.commit()

    def _scope_dir(self, scope: str) -> Path:
        return self.root_dir / _scope_dir_name(scope)

    def has_active_jobs_for_user(self, username: str) -> bool:
        """Return True if *username* has queued or running background variant jobs."""
        user_scope = f"user:{username}"
        if any(scope == user_scope for scope, _book, _lang in self._queue):
            return True
        with self.db._lock:
            row = self.db.execute(
                "SELECT 1 FROM book_variants WHERE scope = ? AND status IN ('running', 'queued') LIMIT 1",
                (user_scope,),
            ).fetchone()
        return row is not None

    def rename_user_scope(self, old_name: str, new_name: str) -> None:
        """Rename a user's sidecar variant directory on disk when renaming an account."""
        old_dir = self._scope_dir(f"user:{old_name}")
        new_dir = self._scope_dir(f"user:{new_name}")
        if not old_dir.exists() or old_dir == new_dir:
            return
        if new_dir.exists():
            # Merge non-conflicting book directories; raise if a conflict exists
            for child in old_dir.iterdir():
                dest = new_dir / child.name
                if dest.exists():
                    raise ValueError("目标用户侧车目录已存在冲突。")
            for child in list(old_dir.iterdir()):
                shutil.move(str(child), str(new_dir / child.name))
            shutil.rmtree(old_dir, ignore_errors=True)
            return
        shutil.move(str(old_dir), str(new_dir))

    def _variant_dir(self, scope: str, book_key: str, lang_slug: str) -> Path:
        if not _valid_book_key(book_key) or not re.fullmatch(r"[a-z0-9-]{2,24}", lang_slug):
            raise ValueError("无效的书目或语言标识。")
        return self.root_dir / _scope_dir_name(scope) / book_key / lang_slug

    def _resolve_scope(
        self, owner: str, book_key: str, *, is_private: bool, is_shared: bool
    ) -> tuple[str, int]:
        if is_private:
            return f"user:{owner}", 1
        if is_shared:
            return "shared", 0
        return f"user:{owner}", 0

    def _row_to_dict(self, row: Any) -> dict[str, Any]:
        keys = row.keys() if hasattr(row, "keys") else ()
        raw_mode = row["render_mode"] if "render_mode" in keys and row["render_mode"] else "lama"
        render_mode = raw_mode if raw_mode in _VALID_RENDER_MODES else "lama"
        return {
            "scope": row["scope"],
            "book": row["book"],
            "lang": row["lang"],
            "lang_slug": row["lang_slug"],
            "status": row["status"],
            "total_pages": int(row["total_pages"] or 0),
            "done_pages": int(row["done_pages"] or 0),
            "use_lama": bool(row["use_lama"]),
            "render_mode": render_mode,
            "is_private": bool(row["is_private"]),
            "error": row["error"] or "",
            "created_at": float(row["created_at"] or 0),
            "updated_at": float(row["updated_at"] or 0),
        }

    def list_visible_variants(
        self,
        owner: str,
        book_keys: list[str],
        *,
        private_mode: bool,
        shared_keys: set[str],
    ) -> dict[str, list[dict[str, Any]]]:
        """Return visible variants per book key honoring strict space isolation."""
        if not book_keys:
            return {}
        user_scope = f"user:{owner}"
        with self.db._lock:
            if private_mode:
                rows = self.db.execute(
                    "SELECT * FROM book_variants WHERE scope = ? OR (scope = 'shared' AND is_private = 0) "
                    "ORDER BY updated_at DESC",
                    (user_scope,),
                ).fetchall()
            else:
                rows = self.db.execute(
                    "SELECT * FROM book_variants WHERE is_private = 0 AND (scope = ? OR scope = 'shared') "
                    "ORDER BY updated_at DESC",
                    (user_scope,),
                ).fetchall()

        allowed = set(book_keys)
        out: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            bk = row["book"]
            if bk not in allowed:
                continue
            if row["scope"] == "shared" and bk not in shared_keys:
                continue
            out.setdefault(bk, []).append(self._row_to_dict(row))
        return out

    def list_book_variants(
        self, owner: str, book_key: str, *, private_mode: bool, is_shared: bool
    ) -> list[dict[str, Any]]:
        shared_set = {book_key} if is_shared else set()
        return self.list_visible_variants(
            owner, [book_key], private_mode=private_mode, shared_keys=shared_set
        ).get(book_key, [])

    def _lookup_row_for_read(
        self, owner: str, book_key: str, lang: str, *, private_mode: bool, is_shared: bool
    ) -> Any | None:
        user_scope = f"user:{owner}"
        scopes = [user_scope]
        if is_shared:
            scopes.append("shared")
        with self.db._lock:
            for scope in scopes:
                if private_mode:
                    row = self.db.execute(
                        "SELECT * FROM book_variants WHERE scope = ? AND book = ? AND lang = ?",
                        (scope, book_key, lang),
                    ).fetchone()
                else:
                    row = self.db.execute(
                        "SELECT * FROM book_variants WHERE scope = ? AND book = ? AND lang = ? AND is_private = 0",
                        (scope, book_key, lang),
                    ).fetchone()
                if row is not None:
                    return row
        return None

    def _find_variant_page_file(self, vdir: Path, page: int) -> tuple[Path, str] | None:
        for ext in _UPLOAD_EXT_ORDER:
            pfile = vdir / f"{page:04d}{ext}"
            if pfile.is_file():
                return pfile, _EXT_TO_MIME[ext]
        return None

    def read_variant_page(
        self,
        owner: str,
        book_key: str,
        page: int,
        lang: str,
        *,
        private_mode: bool,
        is_shared: bool,
    ) -> tuple[bytes, bool, str] | None:
        row = self._lookup_row_for_read(
            owner, book_key, lang, private_mode=private_mode, is_shared=is_shared
        )
        if row is None:
            return None
        vdir = self._variant_dir(row["scope"], book_key, row["lang_slug"])
        found = self._find_variant_page_file(vdir, page)
        if found is None:
            return None
        pfile, mime = found
        return pfile.read_bytes(), bool(row["is_private"]), mime

    def _read_page_json(self, vdir: Path, page: int) -> list[dict[str, Any]] | None:
        meta_path = vdir / f"{page:04d}.json"
        if not meta_path.is_file():
            return None
        try:
            data = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            return None
        return data if isinstance(data, list) else None

    def _write_blocks_atomic(self, vdir: Path, page: int, blocks: list[dict[str, Any]]) -> None:
        vdir.mkdir(parents=True, exist_ok=True, mode=0o700)
        meta_path = vdir / f"{page:04d}.json"
        tmp_meta = vdir / f".{page:04d}.json.tmp"
        tmp_meta.write_text(json.dumps(blocks, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp_meta, meta_path)

    def _write_page_atomic(self, vdir: Path, page: int, img_bytes: bytes, blocks: list[dict[str, Any]]) -> None:
        vdir.mkdir(parents=True, exist_ok=True, mode=0o700)
        img_path = vdir / f"{page:04d}.webp"
        tmp_img = vdir / f".{page:04d}.webp.tmp"
        tmp_img.write_bytes(img_bytes)
        os.replace(tmp_img, img_path)
        self._write_blocks_atomic(vdir, page, blocks)

    def _count_done_pages(self, vdir: Path, render_mode: str = "lama") -> int:
        if not vdir.is_dir():
            return 0
        if render_mode == "bubble":
            return sum(
                1
                for p in vdir.iterdir()
                if p.is_file() and p.suffix == ".json" and not p.name.startswith(".")
            )
        if render_mode == "uploaded":
            return sum(
                1
                for p in vdir.iterdir()
                if p.is_file() and p.suffix.lower() in _EXT_TO_MIME and not p.name.startswith(".")
            )
        return sum(
            1
            for p in vdir.iterdir()
            if p.is_file() and p.suffix == ".webp" and not p.name.startswith(".")
        )

    def get_page_blocks(
        self,
        owner: str,
        book_key: str,
        page: int,
        lang: str,
        *,
        private_mode: bool,
        is_shared: bool,
    ) -> tuple[list[dict[str, Any]] | None, str]:
        row = self._lookup_row_for_read(
            owner, book_key, lang, private_mode=private_mode, is_shared=is_shared
        )
        if row is None:
            return None, ""
        keys = row.keys() if hasattr(row, "keys") else ()
        rmode = row["render_mode"] if "render_mode" in keys and row["render_mode"] else "lama"
        vdir = self._variant_dir(row["scope"], book_key, row["lang_slug"])
        blocks = self._read_page_json(vdir, page)
        if blocks is None:
            blocks = self.translator.get_shared_cached_blocks(book_key, page, lang)
        return blocks, ("bubble" if rmode == "bubble" else "lama")

    def start_job(
        self,
        owner: str,
        lib: Library,
        book_key: str,
        lang: str,
        *,
        render_mode: str | None = None,
        use_lama: bool = True,
        rebuild: bool = False,
        rebuild_mode: str = "",
        is_private: bool = False,
        is_shared: bool = False,
    ) -> dict[str, Any]:
        if book_key not in lib.books:
            raise ValueError("书目已变化，请刷新书库。")
        book = lib.books[book_key]
        total = len(book.files)
        if total <= 0:
            raise ValueError("该书目没有可翻译的图片页面。")
        if render_mode in ("bubble", "lama"):
            norm_mode = render_mode
        else:
            norm_mode = "lama" if use_lama else "bubble"
        eff_lama = bool(use_lama) if norm_mode == "lama" else False

        rmode = rebuild_mode.strip().lower()
        if not rmode and rebuild:
            rmode = "retypeset"
        if rmode and rmode not in _VALID_REBUILD_MODES:
            raise ValueError("无效的重嵌 / 重译模式。")

        clean_lang = lang.strip()[:32] or self.translator.get_effective_config().target_lang
        slug = lang_to_slug(clean_lang)
        scope, priv_flag = self._resolve_scope(
            owner, book_key, is_private=is_private, is_shared=is_shared
        )
        vdir = self._variant_dir(scope, book_key, slug)
        job_key = (scope, book_key, clean_lang)
        changed_pages: int | None = None
        force_status_queued = False

        if rmode and norm_mode == "lama":
            self._paused.add(job_key)
            if rmode == "changed":
                self._job_flags.pop(job_key, None)
                chg = 0
                for p in range(1, total + 1):
                    pfile = vdir / f"{p:04d}.webp"
                    if not pfile.is_file():
                        chg += 1
                        continue
                    cached = self.translator.get_shared_cached_blocks(book_key, p, clean_lang)
                    if cached is not None and not _blocks_equal(cached, self._read_page_json(vdir, p)):
                        pfile.unlink(missing_ok=True)
                        chg += 1
                changed_pages = chg
            elif rmode == "retypeset":
                self._job_flags.pop(job_key, None)
                if vdir.is_dir():
                    for item in list(vdir.iterdir()):
                        if item.is_file() and item.suffix.lower() in _EXT_TO_MIME:
                            item.unlink(missing_ok=True)
            elif rmode == "retranslate":
                self._job_flags[job_key] = {"force_retranslate": True, "skip_typeset": True}
                force_status_queued = True
            elif rmode == "retranslate_bake":
                self._job_flags[job_key] = {"force_retranslate": True, "skip_typeset": False}
                if vdir.is_dir():
                    for item in list(vdir.iterdir()):
                        if item.is_file() and (
                            item.suffix.lower() in _EXT_TO_MIME or item.suffix.lower() == ".json"
                        ):
                            item.unlink(missing_ok=True)
                force_status_queued = True
        else:
            existing_flags = self._job_flags.get(job_key)
            if existing_flags and not existing_flags.get("skip_typeset"):
                # Preserve force_retranslate when resuming a paused retranslate_bake job
                pass
            else:
                self._job_flags.pop(job_key, None)

        if force_status_queued:
            done = 0
            status = "queued"
        elif rmode == "changed" and changed_pages == 0:
            done = total
            status = "done"
        else:
            done = self._count_done_pages(vdir, norm_mode)
            status = "done" if done >= total else "queued"
        now = time.time()

        with self.db._lock:
            self.db.execute(
                "INSERT INTO book_variants(scope, book, lang, lang_slug, status, total_pages, "
                "done_pages, use_lama, render_mode, is_private, error, created_at, updated_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?) "
                "ON CONFLICT(scope, book, lang) DO UPDATE SET "
                "lang_slug=excluded.lang_slug, status=excluded.status, "
                "total_pages=excluded.total_pages, done_pages=excluded.done_pages, "
                "use_lama=excluded.use_lama, render_mode=excluded.render_mode, "
                "is_private=excluded.is_private, error='', updated_at=excluded.updated_at",
                (
                    scope,
                    book_key,
                    clean_lang,
                    slug,
                    status,
                    total,
                    done,
                    int(eff_lama),
                    norm_mode,
                    priv_flag,
                    now,
                    now,
                ),
            )
            self.db.commit()
            row = self.db.execute(
                "SELECT * FROM book_variants WHERE scope = ? AND book = ? AND lang = ?",
                (scope, book_key, clean_lang),
            ).fetchone()

        if status == "queued":
            self._paused.discard(job_key)
            self._job_handles[job_key] = (lib, book)
            if job_key not in self._queue:
                self._queue.append(job_key)
            self._ensure_worker()
        result = self._row_to_dict(row)
        if changed_pages is not None:
            result["changed_pages"] = changed_pages
        return result

    def _ensure_worker(self) -> None:
        if self._worker_task is None or self._worker_task.done():
            self._worker_task = asyncio.create_task(self._worker_loop())

    async def _worker_loop(self) -> None:
        try:
            while self._queue:
                job_key = self._queue.popleft()
                if job_key in self._paused:
                    self._paused.discard(job_key)
                    continue
                try:
                    await self._run_single_job(*job_key)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    scope, book_key, lang = job_key
                    logger.warning("Batch baking job failed (%s/%s): %s", book_key, lang, exc)
                    with self.db._lock:
                        self.db.execute(
                            "UPDATE book_variants SET status = 'failed', error = ?, updated_at = ? "
                            "WHERE scope = ? AND book = ? AND lang = ?",
                            (str(exc)[:180] or "批处理失败。", time.time(), scope, book_key, lang),
                        )
                        self.db.commit()
                finally:
                    self._job_handles.pop(job_key, None)
        finally:
            # Immediately free LaMa RAM once the batch queue drains
            self.translator.onnx_ocr.unload_lama()

    async def _run_single_job(self, scope: str, book_key: str, lang: str) -> None:
        job_key = (scope, book_key, lang)
        handle = self._job_handles.get(job_key)
        if handle is None:
            return
        lib, book = handle
        with self.db._lock:
            row = self.db.execute(
                "SELECT * FROM book_variants WHERE scope = ? AND book = ? AND lang = ?",
                (scope, book_key, lang),
            ).fetchone()
            if row is None:
                return
            slug = row["lang_slug"]
            use_lama = bool(row["use_lama"])
            keys = row.keys() if hasattr(row, "keys") else ()
            raw_mode = row["render_mode"] if "render_mode" in keys and row["render_mode"] else "lama"
            render_mode = "bubble" if raw_mode == "bubble" else "lama"
            total = len(book.files)
            self.db.execute(
                "UPDATE book_variants SET status = 'running', total_pages = ?, error = '', updated_at = ? "
                "WHERE scope = ? AND book = ? AND lang = ?",
                (total, time.time(), scope, book_key, lang),
            )
            self.db.commit()

        vdir = self._variant_dir(scope, book_key, slug)
        vdir.mkdir(parents=True, exist_ok=True, mode=0o700)
        flags = self._job_flags.get(job_key, {})
        force_retranslate = bool(flags.get("force_retranslate"))
        skip_typeset = bool(flags.get("skip_typeset"))
        inpaint_fn = (
            self.translator.onnx_ocr.inpaint_lama
            if (
                render_mode == "lama"
                and not skip_typeset
                and use_lama
                and self.translator.onnx_ocr.is_lama_ready()
            )
            else None
        )

        done = 0
        for p in range(1, total + 1):
            if job_key in self._paused:
                with self.db._lock:
                    self.db.execute(
                        "UPDATE book_variants SET status = 'paused', done_pages = ?, updated_at = ? "
                        "WHERE scope = ? AND book = ? AND lang = ?",
                        (done, time.time(), scope, book_key, lang),
                    )
                    self.db.commit()
                self._paused.discard(job_key)
                return

            if render_mode == "bubble":
                if (vdir / f"{p:04d}.json").is_file():
                    done += 1
                    continue
                blocks = self.translator.get_shared_cached_blocks(book_key, p, lang)
                if blocks is None:
                    raw = await asyncio.to_thread(lib.read_page_bytes, book, p)
                    blocks, used_cfg, _used_lang = await self.translator.translate_image_to_blocks(
                        raw, target_lang=lang
                    )
                    self.translator.save_shared_blocks(book_key, p, lang, blocks, used_cfg)
                self._write_blocks_atomic(vdir, p, blocks)
            elif skip_typeset:
                raw = await asyncio.to_thread(lib.read_page_bytes, book, p)
                blocks, used_cfg, _used_lang = await self.translator.translate_image_to_blocks(
                    raw, target_lang=lang
                )
                self.translator.save_shared_blocks(book_key, p, lang, blocks, used_cfg)
            else:
                if (vdir / f"{p:04d}.webp").is_file():
                    done += 1
                    continue
                raw = await asyncio.to_thread(lib.read_page_bytes, book, p)
                if force_retranslate:
                    blocks, used_cfg, _used_lang = await self.translator.translate_image_to_blocks(
                        raw, target_lang=lang
                    )
                    self.translator.save_shared_blocks(book_key, p, lang, blocks, used_cfg)
                else:
                    blocks = self.translator.get_shared_cached_blocks(book_key, p, lang)
                    if blocks is None:
                        blocks = self._read_page_json(vdir, p)
                    if blocks is None:
                        blocks, used_cfg, _used_lang = await self.translator.translate_image_to_blocks(
                            raw, target_lang=lang
                        )
                        self.translator.save_shared_blocks(book_key, p, lang, blocks, used_cfg)
                font_path = self.translator.resolve_typeset_font_path()
                baked = await asyncio.to_thread(
                    render_translated_page, raw, blocks, inpaint_fn=inpaint_fn, font_path=font_path
                )
                self._write_page_atomic(vdir, p, baked, blocks)

            done += 1
            with self.db._lock:
                self.db.execute(
                    "UPDATE book_variants SET done_pages = ?, updated_at = ? "
                    "WHERE scope = ? AND book = ? AND lang = ?",
                    (done, time.time(), scope, book_key, lang),
                )
                self.db.commit()
            await asyncio.sleep(0.05)

        self._job_flags.pop(job_key, None)
        final_done = self._count_done_pages(vdir, render_mode)
        with self.db._lock:
            self.db.execute(
                "UPDATE book_variants SET status = 'done', done_pages = ?, error = '', updated_at = ? "
                "WHERE scope = ? AND book = ? AND lang = ?",
                (final_done, time.time(), scope, book_key, lang),
            )
            self.db.commit()

    def pause_job(self, owner: str, book_key: str, lang: str, *, private_mode: bool, is_shared: bool) -> dict[str, Any]:
        row = self._lookup_row_for_read(
            owner, book_key, lang, private_mode=private_mode, is_shared=is_shared
        )
        if row is None:
            raise ValueError("未找到对应的精译任务。")
        job_key = (row["scope"], book_key, lang)
        self._paused.add(job_key)
        with self.db._lock:
            self.db.execute(
                "UPDATE book_variants SET status = 'paused', updated_at = ? "
                "WHERE scope = ? AND book = ? AND lang = ?",
                (time.time(), row["scope"], book_key, lang),
            )
            self.db.commit()
            updated = self.db.execute(
                "SELECT * FROM book_variants WHERE scope = ? AND book = ? AND lang = ?",
                (row["scope"], book_key, lang),
            ).fetchone()
        return self._row_to_dict(updated)

    def delete_variant(self, owner: str, book_key: str, lang: str, *, private_mode: bool, is_shared: bool) -> bool:
        row = self._lookup_row_for_read(
            owner, book_key, lang, private_mode=private_mode, is_shared=is_shared
        )
        if row is None:
            return False
        scope = row["scope"]
        self._paused.add((scope, book_key, lang))
        self._job_flags.pop((scope, book_key, lang), None)
        vdir = self._variant_dir(scope, book_key, row["lang_slug"])
        if vdir.exists():
            shutil.rmtree(vdir, ignore_errors=True)
        with self.db._lock:
            self.db.execute(
                "DELETE FROM book_variants WHERE scope = ? AND book = ? AND lang = ?",
                (scope, book_key, lang),
            )
            self.db.commit()
        return True

    def save_uploaded_variant(
        self,
        owner: str,
        lib: Library,
        book_key: str,
        lang: str,
        filename: str,
        tmp_archive: Path,
        *,
        is_private: bool = False,
        is_shared: bool = False,
    ) -> dict[str, Any]:
        if book_key not in lib.books:
            raise ValueError("书目已变化，请刷新书库。")
        clean_lang = lang.strip()[:32]
        if not clean_lang:
            raise ValueError("请填写目标语言名称。")
        safe_name = filename.replace("\\", "/").split("/")[-1].strip()
        if "." not in safe_name:
            raise ValueError("仅支持 ZIP / CBZ / RAR / CBR / 7Z / CB7 压缩包。")
        ext = "." + safe_name.rsplit(".", 1)[1].lower()
        if ext not in ALL_ARCHIVE_EXTS:
            raise ValueError("仅支持 ZIP / CBZ / RAR / CBR / 7Z / CB7 压缩包。")

        slug = lang_to_slug(clean_lang)
        scope, priv_flag = self._resolve_scope(
            owner, book_key, is_private=is_private, is_shared=is_shared
        )
        vdir = self._variant_dir(scope, book_key, slug)
        vdir.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        staging = Path(tempfile.mkdtemp(prefix=f".upload-{slug}-", dir=str(vdir.parent)))
        max_total = self.max_upload_bytes * 2
        written = 0
        try:
            ah = open_path_archive(tmp_archive)
            try:
                raw_members = ah.list_files()
                members = sorted(
                    (m for m in raw_members if _is_valid_archive_image(m)),
                    key=natural_sort_key,
                )
                if not members:
                    raise ValueError("压缩包内未找到可用图片。")
                if len(members) > 5000:
                    raise ValueError("压缩包内图片数量超过 5000 页上限。")
                cum_bytes = 0
                for idx, member in enumerate(members, start=1):
                    data = ah.read_member_fast(
                        member,
                        DEFAULT_MAX_IMAGE_BYTES,
                        max_archive_bytes=self.max_upload_bytes,
                    )
                    cum_bytes += len(data)
                    if cum_bytes > max_total:
                        raise ValueError("压缩包解压后超出容量上限。")
                    mime = detect_image_mime(data)
                    out_ext = _MIME_TO_EXT[mime]
                    (staging / f"{idx:04d}{out_ext}").write_bytes(data)
                    written += 1
            finally:
                ah.close()

            self._paused.add((scope, book_key, clean_lang))
            if vdir.exists():
                shutil.rmtree(vdir, ignore_errors=False)
            os.replace(staging, vdir)
        except Exception:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
            raise

        now = time.time()
        with self.db._lock:
            self.db.execute(
                "INSERT INTO book_variants(scope, book, lang, lang_slug, status, total_pages, "
                "done_pages, use_lama, render_mode, is_private, error, created_at, updated_at) "
                "VALUES(?, ?, ?, ?, 'done', ?, ?, 0, 'uploaded', ?, '', ?, ?) "
                "ON CONFLICT(scope, book, lang) DO UPDATE SET "
                "lang_slug=excluded.lang_slug, status='done', "
                "total_pages=excluded.total_pages, done_pages=excluded.done_pages, "
                "use_lama=0, render_mode='uploaded', "
                "is_private=excluded.is_private, error='', updated_at=excluded.updated_at",
                (scope, book_key, clean_lang, slug, written, written, priv_flag, now, now),
            )
            self.db.commit()
            row = self.db.execute(
                "SELECT * FROM book_variants WHERE scope = ? AND book = ? AND lang = ?",
                (scope, book_key, clean_lang),
            ).fetchone()
        return self._row_to_dict(row)

    async def rebake_page(
        self,
        owner: str,
        lib: Library,
        book_key: str,
        page: int,
        lang: str,
        *,
        private_mode: bool,
        is_shared: bool,
        blocks: list[dict[str, Any]] | None = None,
        use_cached: bool = False,
    ) -> dict[str, Any]:
        row = self._lookup_row_for_read(
            owner, book_key, lang, private_mode=private_mode, is_shared=is_shared
        )
        if row is None:
            raise ValueError("未找到对应的精译版本。")
        if book_key not in lib.books or not 1 <= page <= len(lib.books[book_key].files):
            raise ValueError("书目或页码无效。")
        book = lib.books[book_key]
        keys = row.keys() if hasattr(row, "keys") else ()
        raw_mode = row["render_mode"] if "render_mode" in keys and row["render_mode"] else "lama"
        if raw_mode == "uploaded":
            raise ValueError("用户上传的语言版本不支持重译嵌字。")
        render_mode = "bubble" if raw_mode == "bubble" else "lama"
        vdir = self._variant_dir(row["scope"], book_key, row["lang_slug"])
        raw = await asyncio.to_thread(lib.read_page_bytes, book, page)
        if blocks is None:
            cached_blocks = None
            if use_cached:
                cached_blocks = self.translator.get_shared_cached_blocks(book_key, page, lang)
                if cached_blocks is None:
                    cached_blocks = self._read_page_json(vdir, page)
            if cached_blocks is not None:
                use_blocks = cached_blocks
            else:
                use_blocks, used_cfg, _used_lang = await self.translator.translate_image_to_blocks(
                    raw, target_lang=lang
                )
                self.translator.save_shared_blocks(book_key, page, lang, use_blocks, used_cfg)
        else:
            use_blocks = blocks
            self.translator.save_shared_blocks(book_key, page, lang, use_blocks)

        if render_mode == "bubble":
            self._write_blocks_atomic(vdir, page, use_blocks)
        else:
            use_lama = bool(row["use_lama"]) and self.translator.onnx_ocr.is_lama_ready()
            inpaint_fn = self.translator.onnx_ocr.inpaint_lama if use_lama else None
            try:
                font_path = self.translator.resolve_typeset_font_path()
                baked = await asyncio.to_thread(
                    render_translated_page, raw, use_blocks, inpaint_fn=inpaint_fn, font_path=font_path
                )
            finally:
                if use_lama and (self._worker_task is None or self._worker_task.done()):
                    self.translator.onnx_ocr.unload_lama()
            self._write_page_atomic(vdir, page, baked, use_blocks)

        done = self._count_done_pages(vdir, render_mode)
        with self.db._lock:
            self.db.execute(
                "UPDATE book_variants SET done_pages = ?, updated_at = ? "
                "WHERE scope = ? AND book = ? AND lang = ?",
                (done, time.time(), row["scope"], book_key, lang),
            )
            self.db.commit()
        return {"ok": True, "page": page, "lang": lang, "render_mode": render_mode, "blocks": use_blocks}

    def build_export_cbz(
        self, owner: str, lib: Library, book_key: str, lang: str, *, private_mode: bool, is_shared: bool
    ) -> Path:
        row = self._lookup_row_for_read(
            owner, book_key, lang, private_mode=private_mode, is_shared=is_shared
        )
        if row is None:
            raise ValueError("未找到对应的精译版本。")
        if book_key not in lib.books:
            raise ValueError("书目已变化，请刷新。")
        book = lib.books[book_key]
        keys = row.keys() if hasattr(row, "keys") else ()
        raw_mode = row["render_mode"] if "render_mode" in keys and row["render_mode"] else "lama"
        vdir = self._variant_dir(row["scope"], book_key, row["lang_slug"])
        fd, tmp_name = tempfile.mkstemp(prefix="moyu_export_", suffix=".cbz")
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_STORED) as zf:
                if raw_mode == "uploaded":
                    total = int(row["total_pages"] or 0)
                    for p in range(1, total + 1):
                        found = self._find_variant_page_file(vdir, p)
                        if found is not None:
                            pfile, _mime = found
                            zf.writestr(f"{p:04d}{pfile.suffix.lower()}", pfile.read_bytes())
                else:
                    for p in range(1, len(book.files) + 1):
                        pfile = vdir / f"{p:04d}.webp"
                        if pfile.is_file():
                            zf.writestr(f"{p:04d}.webp", pfile.read_bytes())
                        else:
                            orig = lib.read_page_bytes(book, p)
                            ext = Path(book.files[p - 1]).suffix.lower() or ".jpg"
                            zf.writestr(f"{p:04d}{ext}", orig)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
        return tmp_path

    async def close(self) -> None:
        self._queue.clear()
        if self._worker_task is not None and not self._worker_task.done():
            self._worker_task.cancel()
            try:
                await self._worker_task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        self._worker_task = None
        self._job_handles.clear()
        self.translator.onnx_ocr.unload_lama()

    def _book_access_flags(self, request: web.Request, key: str) -> tuple[bool, bool, bool]:
        """Return ``(private_mode, is_private_item, is_shared_item)``."""
        lib: Library = request["lib"]
        session = request["a"]
        private_mode = bool(session.get("private_mode"))
        is_priv_lib = bool(session.get("lib_private"))
        if isinstance(lib, CompositeLibrary):
            is_priv_item = is_priv_lib or lib.is_key_private(key)
            is_shared_item = (not is_priv_item) and lib.is_key_shared(key)
        else:
            is_priv_item = is_priv_lib
            is_shared_item = (not is_priv_item) and bool(session.get("lib_shared"))
        return private_mode, is_priv_item, is_shared_item

    async def handle_list_jobs(self, request: web.Request) -> web.Response:
        owner = request["u"]["name"]
        private_mode = bool(request["a"].get("private_mode"))
        user_scope = f"user:{owner}"
        with self.db._lock:
            if private_mode:
                rows = self.db.execute(
                    "SELECT * FROM book_variants WHERE scope = ? OR (scope = 'shared' AND is_private = 0) "
                    "ORDER BY updated_at DESC LIMIT 80",
                    (user_scope,),
                ).fetchall()
            else:
                rows = self.db.execute(
                    "SELECT * FROM book_variants WHERE is_private = 0 AND (scope = ? OR scope = 'shared') "
                    "ORDER BY updated_at DESC LIMIT 80",
                    (user_scope,),
                ).fetchall()
        return web.json_response({"jobs": [self._row_to_dict(r) for r in rows]})

    async def handle_book_variants(self, request: web.Request) -> web.Response:
        key = request.match_info["key"]
        owner = request["u"]["name"]
        private_mode, is_priv_item, is_shared_item = self._book_access_flags(request, key)
        if is_priv_item and not private_mode:
            return fail("书目不存在。", 404)
        items = self.list_book_variants(
            owner, key, private_mode=private_mode, is_shared=is_shared_item
        )
        return web.json_response(
            {
                "variants": items,
                "lama_ready": self.translator.onnx_ocr.is_lama_ready(),
            }
        )

    async def handle_start(self, request: web.Request) -> web.Response:
        key = request.match_info["key"]
        owner = request["u"]["name"]
        lib: Library = request["lib"]
        private_mode, is_priv_item, is_shared_item = self._book_access_flags(request, key)
        if is_priv_item and not private_mode:
            return fail("书目不存在。", 404)
        try:
            payload = await request.json() if request.content_length else {}
            if not isinstance(payload, dict):
                raise ValueError("请求体必须是 JSON 对象。")
            cfg = self.translator.get_effective_config()
            lang = str(payload.get("lang") or cfg.target_lang).strip()[:32] or cfg.target_lang
            raw_rm = str(payload.get("render_mode", "")).strip().lower()
            use_lama = bool(payload.get("use_lama", True))
            rebuild = bool(payload.get("rebuild", False))
            rebuild_mode = str(payload.get("rebuild_mode", "")).strip().lower()
            render_mode = raw_rm if raw_rm in ("bubble", "lama") else ("lama" if use_lama else "bubble")
            eff_rebuild = rebuild_mode or ("retypeset" if rebuild else "")
            if not cfg.enabled and not (render_mode == "lama" and eff_rebuild in ("changed", "retypeset")):
                raise ValueError("请先在「管理中心 → 翻译与日志」配置翻译层。")
            job = self.start_job(
                owner,
                lib,
                key,
                lang,
                render_mode=render_mode,
                use_lama=use_lama,
                rebuild=rebuild,
                rebuild_mode=rebuild_mode,
                is_private=is_priv_item,
                is_shared=is_shared_item,
            )
            body: dict[str, Any] = {
                "ok": True,
                "variant": job,
                "lama_ready": self.translator.onnx_ocr.is_lama_ready(),
            }
            if "changed_pages" in job:
                body["changed_pages"] = job["changed_pages"]
            return web.json_response(body, status=202)
        except ValueError as exc:
            return fail(str(exc), 400)

    async def handle_page_blocks(self, request: web.Request) -> web.Response:
        key = request.match_info["key"]
        page = int(request.match_info["page"])
        lang = request.query.get("lang", "").strip()
        if not lang:
            return fail("请指定目标语言。", 400)
        owner = request["u"]["name"]
        private_mode, is_priv_item, is_shared_item = self._book_access_flags(request, key)
        if is_priv_item and not private_mode:
            return fail("书目不存在。", 404)
        blocks, render_mode = self.get_page_blocks(
            owner, key, page, lang, private_mode=private_mode, is_shared=is_shared_item
        )
        if blocks is None:
            return web.json_response({"mode": "blocks", "blocks": [], "found": False, "lang": lang})
        return web.json_response(
            {"mode": "blocks", "blocks": blocks, "found": True, "render_mode": render_mode, "lang": lang}
        )

    async def handle_pause(self, request: web.Request) -> web.Response:
        key = request.match_info["key"]
        owner = request["u"]["name"]
        private_mode, is_priv_item, is_shared_item = self._book_access_flags(request, key)
        if is_priv_item and not private_mode:
            return fail("书目不存在。", 404)
        try:
            payload = await request.json()
            lang = str(payload.get("lang", "")).strip()
            if not lang:
                raise ValueError("请指定目标语言。")
            job = self.pause_job(
                owner, key, lang, private_mode=private_mode, is_shared=is_shared_item
            )
            return web.json_response({"ok": True, "variant": job})
        except ValueError as exc:
            return fail(str(exc), 400)

    async def handle_delete(self, request: web.Request) -> web.Response:
        key = request.match_info["key"]
        owner = request["u"]["name"]
        private_mode, is_priv_item, is_shared_item = self._book_access_flags(request, key)
        if is_priv_item and not private_mode:
            return fail("书目不存在。", 404)
        try:
            payload = await request.json()
            lang = str(payload.get("lang", "")).strip()
            if not lang:
                raise ValueError("请指定目标语言。")
            deleted = self.delete_variant(
                owner, key, lang, private_mode=private_mode, is_shared=is_shared_item
            )
            return web.json_response({"ok": deleted})
        except ValueError as exc:
            return fail(str(exc), 400)

    async def handle_rebake_page(self, request: web.Request) -> web.Response:
        key = request.match_info["key"]
        page = int(request.match_info["page"])
        owner = request["u"]["name"]
        lib: Library = request["lib"]
        private_mode, is_priv_item, is_shared_item = self._book_access_flags(request, key)
        if is_priv_item and not private_mode:
            return fail("书目不存在。", 404)
        try:
            payload = await request.json()
            lang = str(payload.get("lang", "")).strip()
            if not lang:
                raise ValueError("请指定目标语言。")
            raw_blocks = payload.get("blocks")
            blocks = raw_blocks if isinstance(raw_blocks, list) else None
            use_cached = bool(payload.get("use_cached", False))
            res = await self.rebake_page(
                owner,
                lib,
                key,
                page,
                lang,
                private_mode=private_mode,
                is_shared=is_shared_item,
                blocks=blocks,
                use_cached=use_cached,
            )
            return web.json_response(res)
        except ValueError as exc:
            return fail(str(exc), 400)
        except Exception as exc:
            logger.warning("Rebake page failed: %s", exc)
            return fail(str(exc)[:160] or "重译失败。", 502)

    async def handle_export(self, request: web.Request) -> web.Response:
        key = request.match_info["key"]
        lang = request.query.get("lang", "").strip()
        if not lang:
            return fail("请指定目标语言。", 400)
        owner = request["u"]["name"]
        lib: Library = request["lib"]
        private_mode, is_priv_item, is_shared_item = self._book_access_flags(request, key)
        if is_priv_item and not private_mode:
            return fail("书目不存在。", 404)
        try:
            tmp_path = await asyncio.to_thread(
                self.build_export_cbz,
                owner,
                lib,
                key,
                lang,
                private_mode=private_mode,
                is_shared=is_shared_item,
            )
        except ValueError as exc:
            return fail(str(exc), 400)

        book_name = lib.books[key].name if key in lib.books else key
        stem = re.sub(r"\.(?:zip|cbz|rar|cbr|7z|cb7)$", "", book_name, flags=re.IGNORECASE)
        fname = urllib.parse.quote(f"{stem} [{lang}].cbz")
        resp = web.StreamResponse(
            headers={
                "Content-Type": "application/vnd.comicbook+zip",
                "Content-Disposition": f"attachment; filename*=UTF-8''{fname}",
                "Cache-Control": "no-store",
            }
        )
        await resp.prepare(request)
        try:
            with tmp_path.open("rb") as fh:
                while True:
                    chunk = fh.read(256 * 1024)
                    if not chunk:
                        break
                    await resp.write(chunk)
            await resp.write_eof()
        finally:
            tmp_path.unlink(missing_ok=True)
        return resp

    async def handle_upload(self, request: web.Request) -> web.Response:
        key = request.match_info["key"]
        owner = request["u"]["name"]
        lib: Library = request["lib"]
        private_mode, is_priv_item, is_shared_item = self._book_access_flags(request, key)
        if is_priv_item and not private_mode:
            return fail("书目不存在。", 404)
        if is_shared_item and not (request["u"]["admin"] or request["u"]["editor"]):
            return fail("向公共书库上传其他语言版本需要编辑或管理员权限。", 403)
        if key not in lib.books:
            return fail("书目已变化，请刷新书库。", 404)

        lang = ""
        filename = ""
        tmp_path: Path | None = None
        try:
            reader = await request.multipart()
            while True:
                part = await reader.next()
                if part is None:
                    break
                if part.name == "lang":
                    lang = (await part.text()).strip()[:32]
                elif part.name == "file" and part.filename:
                    filename = part.filename.replace("\\", "/").split("/")[-1].strip()
                    if (
                        not filename
                        or len(filename) > 200
                        or "." not in filename
                        or ("." + filename.rsplit(".", 1)[1].lower()) not in ALL_ARCHIVE_EXTS
                    ):
                        raise ValueError("仅支持 ZIP / CBZ / RAR / CBR / 7Z / CB7 压缩包。")
                    suffix = "." + filename.rsplit(".", 1)[1].lower()
                    fd, tmp_name = tempfile.mkstemp(prefix="moyu_var_up_", suffix=suffix)
                    tmp_path = Path(tmp_name)
                    total = 0
                    with os.fdopen(fd, "wb") as fh:
                        while True:
                            chunk = await part.read_chunk(256 * 1024)
                            if not chunk:
                                break
                            total += len(chunk)
                            if total > self.max_upload_bytes:
                                raise ValueError(
                                    f"上传文件超过 {self.max_upload_bytes // (1024 * 1024)} MiB 上限。"
                                )
                            fh.write(chunk)
                    if total <= 0:
                        raise ValueError("不能上传空文件。")

            if not lang:
                raise ValueError("请填写目标语言名称。")
            if tmp_path is None or not filename:
                raise ValueError("请选择要上传的漫画压缩包。")

            variant = await asyncio.to_thread(
                self.save_uploaded_variant,
                owner,
                lib,
                key,
                lang,
                filename,
                tmp_path,
                is_private=is_priv_item,
                is_shared=is_shared_item,
            )
            return web.json_response({"ok": True, "variant": variant})
        except ValueError as exc:
            return fail(str(exc), 400)
        except Exception as exc:
            logger.warning("Variant upload failed: %s", exc)
            return fail("上传语言版本失败，请确认压缩包格式正确。", 422)
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
