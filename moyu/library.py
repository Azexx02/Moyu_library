"""Multi-protocol comic and document library scanner with archive & metadata scraping."""

from __future__ import annotations

import asyncio
import hashlib
import posixpath
import re
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

from aiohttp import web

from moyu.archives import ALL_ARCHIVE_EXTS
from moyu.metadata import (
    merge_parsed_meta,
    parse_comic_name,
    parse_comicinfo_xml,
    parse_info_json,
)
from moyu.storage import (
    SMBBackend,
    StorageBackend,
    configure_smb,
    require_smbclient,
    validate_smb_path,
)

__all__ = [
    "ARCHIVE_EXTS",
    "DOC_EXTS",
    "IMAGE_EXTS",
    "BookEntry",
    "CompositeLibrary",
    "Library",
    "configure_smb",
    "detect_image_mime",
    "natural_sort_key",
    "require_smbclient",
    "validate_smb_path",
]

IMAGE_EXTS = (".webp", ".png", ".jpg", ".jpeg", ".gif", ".avif", ".bmp")
DOC_EXTS = (".pdf", ".doc", ".docx", ".txt", ".epub", ".md")
ARCHIVE_EXTS = ALL_ARCHIVE_EXTS
DEFAULT_MAX_IMAGE_BYTES = 48 * 1024 * 1024
DEFAULT_MAX_ARCHIVE_BYTES = 256 * 1024 * 1024
MAX_SIDECAR_META_BYTES = 512 * 1024


def natural_sort_key(name: str) -> list[int | str]:
    """Sort key ordering embedded numbers numerically (e.g. 1, 2, 10)."""
    return [
        int(part) if part.isdecimal() else part.lower()
        for part in re.split(r"(\d+)", name)
    ]


def detect_image_mime(data: bytes) -> str:
    """Infer image MIME subtype from magic bytes."""
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "webp"
    if data.startswith(b"\xff\xd8"):
        return "jpeg"
    if data.startswith(b"\x89PNG"):
        return "png"
    if data.startswith(b"GIF8"):
        return "gif"
    if data.startswith(b"BM"):
        return "bmp"
    if data[4:12] in (b"ftypavif", b"ftypavis"):
        return "avif"
    raise ValueError("不支持的图片格式。")


@dataclass(frozen=True)
class BookEntry:
    """Represents either a folder of images or a comic archive (ZIP/CBZ/RAR/CBR/7Z/CB7)."""

    kind: str  # "folder" or "archive"
    path: str
    files: list[str]
    cover: str


def _is_valid_archive_image(name: str) -> bool:
    if name.endswith("/") or "\\" in name or "\x00" in name:
        return False
    parts = name.split("/")
    if any(not p or p in (".", "..") or p.startswith(".") or p == "__MACOSX" for p in parts):
        return False
    return parts[-1].lower().endswith(IMAGE_EXTS)


def _find_meta_member(members: list[str]) -> tuple[str, str] | None:
    """Return ``(member_name, kind)`` for ComicInfo.xml or info.json if present."""
    for member in members:
        base = posixpath.basename(member).lower()
        if base == "comicinfo.xml":
            return member, "comicinfo"
    for member in members:
        base = posixpath.basename(member).lower()
        if base == "info.json":
            return member, "infojson"
    return None


def _parse_sidecar(raw: bytes, kind: str) -> dict[str, Any] | None:
    try:
        if kind == "comicinfo":
            return parse_comicinfo_xml(raw)
        if kind == "infojson":
            return parse_info_json(raw)
    except Exception:
        return None
    return None


_SENTINEL = object()


class Library:
    """Active storage session holding scanned comics, archives, documents, and caches."""

    def __init__(
        self,
        backend: StorageBackend | str,
        user: str | None = None,
        password: str | None = None,
        *,
        max_image_bytes: int = DEFAULT_MAX_IMAGE_BYTES,
        max_archive_bytes: int = DEFAULT_MAX_ARCHIVE_BYTES,
        is_shared: bool = False,
        db: Any = None,
        persist_index: bool = False,
    ) -> None:
        if isinstance(backend, StorageBackend):
            self.backend = backend
        else:
            self.backend = SMBBackend(backend, user or "", password or "")
        self.path = self.backend.root_path
        self.protocol = self.backend.protocol
        self.max_image_bytes = max_image_bytes
        self.max_archive_bytes = max_archive_bytes
        self.is_shared = bool(is_shared)
        self.db = db
        self.persist_index = bool(persist_index and db is not None)
        self.books: dict[str, BookEntry] = {}
        self.docs: dict[str, str] = {}
        self.parsed: dict[str, dict[str, Any]] = {}
        self.items: list[list[Any]] = []
        self.thumbs: OrderedDict[tuple[str, int], bytes] = OrderedDict()
        self.preview: tuple[str, bytes | None] = ("", None)
        self._folder_sidecars: dict[str, tuple[str, str] | None] = {}
        self._archive_stats: dict[str, tuple[int, int]] = {}
        self.busy = True
        self.last = time.monotonic()
        self.errors = 0
        self.closed = False
        self.task: asyncio.Task[None] | None = None

    def hydrate_from_index(self, max_age_sec: float = 300.0) -> tuple[bool, bool]:
        """Populate state from persistent SQLite index if allowed.

        Returns ``(hydrated, is_fresh)``.
        """
        if not self.persist_index or self.db is None:
            return False, False
        cached = self.db.get_library_index(self.path)
        if not cached:
            return False, False
        payload, stamp = cached
        raw_books = payload.get("books")
        raw_docs = payload.get("docs")
        raw_parsed = payload.get("parsed")
        raw_items = payload.get("items")
        if not (
            isinstance(raw_books, dict)
            and isinstance(raw_docs, dict)
            and isinstance(raw_parsed, dict)
            and isinstance(raw_items, list)
        ):
            return False, False
        try:
            books = {
                k: BookEntry(
                    kind=str(v["kind"]),
                    path=str(v["path"]),
                    files=list(v["files"]),
                    cover=str(v["cover"]),
                )
                for k, v in raw_books.items()
            }
        except Exception:
            return False, False
        self.books = books
        self.docs = {str(k): str(v) for k, v in raw_docs.items()}
        self.parsed = {str(k): v for k, v in raw_parsed.items() if isinstance(v, dict)}
        self.items = raw_items
        self.busy = False
        is_fresh = (time.time() - stamp) < max_age_sec
        return True, is_fresh

    @property
    def display_name(self) -> str:
        return self.backend.display_name

    def disconnect(self) -> None:
        self.closed = True
        self.backend.close()

    def folder(
        self, path: str
    ) -> tuple[list[str], list[str], str | None, list[str], list[str]]:
        files: list[str] = []
        dirs: list[str] = []
        cover: str | None = None
        docs: list[str] = []
        archives: list[str] = []
        sidecar_names: list[str] = []

        for entry in self.backend.list_dir(path):
            name = entry.name
            if name in ("thumb", ".thumb") and entry.is_file:
                cover = name
            if (
                name.startswith((".", "@", "#", "$"))
                or name == "__MACOSX"
                or "\\" in name
                or "/" in name
            ):
                continue
            lower = name.lower()
            if entry.is_dir:
                dirs.append(self.backend.join(path, name))
            elif entry.is_file and lower.endswith(DOC_EXTS) and not name.startswith("~$"):
                docs.append(name)
            elif entry.is_file and lower.endswith(ARCHIVE_EXTS):
                archives.append(name)
                if entry.mtime_ns > 0 and entry.size > 0:
                    arc_path = self.backend.join(path, name)
                    self._archive_stats[arc_path] = (entry.mtime_ns, entry.size)
            elif entry.is_file and lower.endswith(IMAGE_EXTS):
                if lower.startswith(("cover.", "thumb.")):
                    cover = cover or name
                else:
                    files.append(name)
            elif entry.is_file and lower in ("comicinfo.xml", "info.json"):
                sidecar_names.append(name)

        self._folder_sidecars[path] = _find_meta_member(sidecar_names)
        numeric_files = [f for f in files if f.split(".")[0].isdecimal()]
        chosen = numeric_files or files
        return (
            dirs,
            sorted(chosen, key=natural_sort_key),
            cover,
            docs,
            sorted(archives, key=natural_sort_key),
        )

    def _scrape_folder_meta(self, path: str) -> dict[str, Any] | None:
        cached = self._folder_sidecars.pop(path, _SENTINEL)
        if cached is _SENTINEL:
            try:
                entries = self.backend.list_dir(path)
            except Exception:
                return None
            match = _find_meta_member([e.name for e in entries if e.is_file])
        else:
            match = cached  # type: ignore[assignment]
        if not match:
            return None
        meta_name, kind = match
        try:
            raw = self.backend.read_bytes(
                self.backend.join(path, meta_name), MAX_SIDECAR_META_BYTES
            )
        except Exception:
            return None
        return _parse_sidecar(raw, kind)

    def _inspect_archive(
        self, archive_path: str
    ) -> tuple[BookEntry, dict[str, Any] | None] | None:
        stat_sig = self._archive_stats.pop(archive_path, None)
        if (
            self.persist_index
            and self.db is not None
            and stat_sig is not None
            and stat_sig[0] > 0
            and stat_sig[1] > 0
        ):
            cached = self.db.get_archive_meta(archive_path, stat_sig[0], stat_sig[1])
            if cached is not None:
                entry_d, parsed_d = cached
                try:
                    entry = BookEntry(
                        kind=str(entry_d["kind"]),
                        path=str(entry_d["path"]),
                        files=list(entry_d["files"]),
                        cover=str(entry_d["cover"]),
                    )
                    return entry, parsed_d or None
                except Exception:
                    pass

        with self.backend.open_archive_handle(archive_path, self.max_archive_bytes) as arc:
            all_files = arc.list_files()
            members = [name for name in all_files if _is_valid_archive_image(name)]
            if not members:
                return None
            meta_extra: dict[str, Any] | None = None
            meta_match = _find_meta_member(all_files)
            if meta_match:
                try:
                    raw_meta = arc.read_member(meta_match[0], MAX_SIDECAR_META_BYTES)
                    meta_extra = _parse_sidecar(raw_meta, meta_match[1])
                except Exception:
                    meta_extra = None

        cover: str | None = None
        pages: list[str] = []
        for member in members:
            base = posixpath.basename(member).lower()
            if base.startswith(("cover.", "thumb.")):
                cover = cover or member
            else:
                pages.append(member)
        if not pages:
            pages = members
        pages.sort(key=natural_sort_key)
        entry = BookEntry(
            kind="archive",
            path=archive_path,
            files=pages,
            cover=cover or pages[0],
        )
        if (
            self.persist_index
            and self.db is not None
            and stat_sig is not None
            and stat_sig[0] > 0
            and stat_sig[1] > 0
        ):
            try:
                self.db.save_archive_meta(
                    archive_path,
                    stat_sig[0],
                    stat_sig[1],
                    {
                        "kind": entry.kind,
                        "path": entry.path,
                        "files": entry.files,
                        "cover": entry.cover,
                    },
                    meta_extra or {},
                )
            except Exception:
                pass
        return entry, meta_extra

    async def scan(
        self,
        first: tuple[list[str], list[str], str | None, list[str], list[str]],
    ) -> None:
        todo: list[
            tuple[
                str,
                tuple[list[str], list[str], str | None, list[str], list[str]] | None,
            ]
        ] = [(self.path, first)]
        self.busy = True
        errors = 0
        had_items = bool(self.items)
        books: dict[str, BookEntry] = {}
        docs: dict[str, str] = {}
        parsed: dict[str, dict[str, Any]] = {}
        items: list[list[Any]] = []
        if not had_items:
            self.errors = 0
            self.books = books
            self.docs = docs
            self.parsed = parsed
            self.items = items
        try:
            while todo and not self.closed:
                path, res = todo.pop()
                try:
                    dirs, files, cover, doc_names, archives = res or await asyncio.to_thread(
                        self.folder, path
                    )
                except Exception:
                    errors += 1
                    if not had_items:
                        self.errors = errors
                    continue

                for name in sorted(doc_names, key=natural_sort_key):
                    doc = self.backend.join(path, name)
                    key = hashlib.sha256(doc.encode()).hexdigest()[:24]
                    docs[key] = doc
                    items.append(
                        [
                            key,
                            name,
                            0,
                            name.rsplit(".", 1)[1].lower(),
                            self.backend.relative_path(doc),
                        ]
                    )

                if len(archives) > 1:
                    arc_sem = asyncio.Semaphore(4)

                    async def _inspect_one(arc_name: str) -> tuple[str, Any]:
                        arc_path = self.backend.join(path, arc_name)
                        async with arc_sem:
                            try:
                                res_item = await asyncio.to_thread(
                                    self._inspect_archive, arc_path
                                )
                                return arc_path, res_item
                            except Exception:
                                return arc_path, "ERROR"

                    arc_results = await asyncio.gather(
                        *(_inspect_one(name) for name in archives)
                    )
                    for name, (archive_path, inspected) in zip(archives, arc_results):
                        if inspected == "ERROR":
                            errors += 1
                            if not had_items:
                                self.errors = errors
                            continue
                        if inspected is None:
                            continue
                        entry, extra = inspected
                        key = hashlib.sha256(archive_path.encode()).hexdigest()[:24]
                        books[key] = entry
                        parsed[key] = merge_parsed_meta(parse_comic_name(name), extra)
                        items.append([key, name, len(entry.files)])
                else:
                    for name in archives:
                        archive_path = self.backend.join(path, name)
                        try:
                            inspected = await asyncio.to_thread(
                                self._inspect_archive, archive_path
                            )
                        except Exception:
                            errors += 1
                            if not had_items:
                                self.errors = errors
                            continue
                        if inspected is None:
                            continue
                        entry, extra = inspected
                        key = hashlib.sha256(archive_path.encode()).hexdigest()[:24]
                        books[key] = entry
                        parsed[key] = merge_parsed_meta(parse_comic_name(name), extra)
                        items.append([key, name, len(entry.files)])

                if files:
                    key = hashlib.sha256(path.encode()).hexdigest()[:24]
                    display = self.backend.basename(path) or path
                    extra = await asyncio.to_thread(self._scrape_folder_meta, path)
                    books[key] = BookEntry(
                        kind="folder",
                        path=path,
                        files=files,
                        cover=cover or files[0],
                    )
                    parsed[key] = merge_parsed_meta(parse_comic_name(display), extra)
                    items.append([key, display, len(files)])

                todo.extend(
                    (d, None) for d in sorted(dirs, key=natural_sort_key, reverse=True)
                )

            if not self.closed:
                self.books = books
                self.docs = docs
                self.parsed = parsed
                self.items = items
                self.errors = errors
                if self.persist_index and self.db is not None and errors == 0:
                    try:
                        self.db.save_library_index(
                            self.path,
                            {
                                "books": {
                                    k: {
                                        "kind": v.kind,
                                        "path": v.path,
                                        "files": v.files,
                                        "cover": v.cover,
                                    }
                                    for k, v in books.items()
                                },
                                "docs": docs,
                                "parsed": parsed,
                                "items": items,
                            },
                        )
                    except Exception:
                        pass
        finally:
            self.busy = False

    def read_page_bytes(self, book: BookEntry, index: int) -> bytes:
        """Read image bytes for page *index* (0 = cover, 1..N = pages)."""
        if index == 0:
            target = book.cover
        elif 1 <= index <= len(book.files):
            target = book.files[index - 1]
        else:
            raise IndexError("页码超出范围。")

        if book.kind == "archive":
            with self.backend.open_archive_handle(book.path, self.max_archive_bytes) as arc:
                if index == 0:
                    return arc.read_member(target, self.max_image_bytes)
                return arc.read_member_fast(
                    target, self.max_image_bytes, self.max_archive_bytes
                )

        return self.backend.read_bytes(
            self.backend.join(book.path, target), self.max_image_bytes
        )

    def read_page_response(self, book: BookEntry, index: int) -> web.Response:
        """Read page image and return an aiohttp Response with sniffed MIME type."""
        data = self.read_page_bytes(book, index)
        mime = detect_image_mime(data)
        return web.Response(body=data, content_type=f"image/{mime}")

    def backend_for(self, _key: str) -> StorageBackend:
        return self.backend

    def backend_for_path(self, _path: str) -> StorageBackend:
        return self.backend

    def is_key_private(self, _key: str) -> bool:
        return False

    def is_key_shared(self, _key: str) -> bool:
        return bool(self.is_shared)

    def read(self, folder: str, file: str) -> web.Response:
        """Read a single image file from a folder path (legacy helper)."""
        data = self.backend.read_bytes(
            self.backend.join(folder, file), self.max_image_bytes
        )
        mime = detect_image_mime(data)
        return web.Response(body=data, content_type=f"image/{mime}")


class CompositeLibrary:
    """Virtual aggregated library merging multiple Library sources into one view."""

    def __init__(
        self,
        sources: list[tuple[str, bool, Library]],
        display_name: str = "全部书库",
        only_private: bool = False,
        initial_errors: list[dict[str, str]] | None = None,
        db: Any = None,
    ) -> None:
        self.sources = sources
        self.display_name = display_name
        self.only_private = only_private
        self.db = db
        self.protocol = "multi"
        self.path = ""
        self.books: dict[str, BookEntry] = {}
        self.docs: dict[str, str] = {}
        self.parsed: dict[str, dict[str, Any]] = {}
        self.items: list[list[Any]] = []
        self.thumbs: OrderedDict[tuple[str, int], bytes] = OrderedDict()
        self.preview: tuple[str, bytes | None] = ("", None)
        self.key_lib: dict[str, Library] = {}
        self.path_lib: dict[str, Library] = {}
        self.item_sources: dict[str, dict[str, Any]] = {}
        self.initial_errors: list[dict[str, str]] = list(initial_errors or [])
        self.source_errors: list[dict[str, str]] = list(self.initial_errors)
        self.busy = True
        self.last = time.monotonic()
        self.errors = 0
        self.closed = False
        self.task: asyncio.Task[None] | None = None

    def hydrate_from_index(self, max_age_sec: float = 300.0) -> tuple[bool, bool]:
        """Hydrate non-private sub-libraries from SQLite index for instant view opening."""
        if self.only_private:
            return False, False
        books: dict[str, BookEntry] = {}
        docs: dict[str, str] = {}
        parsed: dict[str, dict[str, Any]] = {}
        items: list[list[Any]] = []
        key_lib: dict[str, Library] = {}
        path_lib: dict[str, Library] = {}
        item_sources: dict[str, dict[str, Any]] = {}
        seen_keys: set[str] = set()
        any_hydrated = False
        all_fresh = True
        for src_name, src_priv, sub in self.sources:
            if src_priv:
                all_fresh = False
                continue
            ok, fresh = sub.hydrate_from_index(max_age_sec=max_age_sec)
            if not ok:
                all_fresh = False
                continue
            any_hydrated = True
            if not fresh:
                all_fresh = False
            for item in sub.items:
                key = item[0]
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                items.append(item)
                key_lib[key] = sub
                item_sources[key] = {
                    "name": src_name,
                    "is_private": src_priv,
                    "is_shared": bool(sub.is_shared),
                }
                if key in sub.books:
                    books[key] = sub.books[key]
                    path_lib[sub.books[key].path] = sub
                if key in sub.docs:
                    docs[key] = sub.docs[key]
                    path_lib[sub.docs[key]] = sub
                if key in sub.parsed:
                    parsed[key] = sub.parsed[key]
        if any_hydrated:
            self.books = books
            self.docs = docs
            self.parsed = parsed
            self.items = items
            self.key_lib = key_lib
            self.path_lib = path_lib
            self.item_sources = item_sources
            if all_fresh:
                self.busy = False
        return any_hydrated, (any_hydrated and all_fresh)

    def backend_for(self, key: str) -> StorageBackend:
        sub = self.key_lib.get(key)
        if sub is None:
            raise KeyError("书目不存在或所属书库已断开。")
        return sub.backend

    def backend_for_path(self, path: str) -> StorageBackend:
        sub = self.path_lib.get(path)
        if sub is None:
            raise KeyError("文档不存在或所属书库已断开。")
        return sub.backend

    def is_key_private(self, key: str) -> bool:
        info = self.item_sources.get(key)
        return bool(info and info.get("is_private"))

    def is_key_shared(self, key: str) -> bool:
        info = self.item_sources.get(key)
        return bool(info and info.get("is_shared"))

    def disconnect(self) -> None:
        self.closed = True
        for _name, _is_priv, sub in self.sources:
            try:
                sub.disconnect()
            except Exception:
                pass

    async def scan(self) -> None:
        self.busy = True
        self.errors = 0
        self.source_errors = list(self.initial_errors)
        books: dict[str, BookEntry] = {}
        docs: dict[str, str] = {}
        parsed: dict[str, dict[str, Any]] = {}
        items: list[list[Any]] = []
        key_lib: dict[str, Library] = {}
        path_lib: dict[str, Library] = {}
        item_sources: dict[str, dict[str, Any]] = {}
        seen_keys: set[str] = set()
        sem = asyncio.Semaphore(4)

        def _merge_source(src_name: str, src_priv: bool, sub: Library) -> None:
            self.errors += sub.errors
            for item in sub.items:
                key = item[0]
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                items.append(item)
                key_lib[key] = sub
                item_sources[key] = {
                    "name": src_name,
                    "is_private": src_priv,
                    "is_shared": bool(sub.is_shared),
                }
                if key in sub.books:
                    books[key] = sub.books[key]
                    path_lib[sub.books[key].path] = sub
                if key in sub.docs:
                    docs[key] = sub.docs[key]
                    path_lib[sub.docs[key]] = sub
                if key in sub.parsed:
                    parsed[key] = sub.parsed[key]
            # Publish incrementally so UI populates while remaining sources scan
            self.books = books
            self.docs = docs
            self.parsed = parsed
            self.items = items
            self.key_lib = key_lib
            self.path_lib = path_lib
            self.item_sources = item_sources

        async def _scan_one(src_name: str, src_priv: bool, sub: Library) -> None:
            if self.closed:
                return
            async with sem:
                if self.closed:
                    return
                try:
                    first = await asyncio.wait_for(
                        asyncio.to_thread(sub.folder, sub.path), 15
                    )
                    await sub.scan(first)
                except Exception as exc:
                    self.errors += 1
                    self.source_errors.append(
                        {
                            "name": src_name,
                            "protocol": sub.protocol,
                            "path": sub.path,
                            "error": str(exc).strip() or "存储源读取失败",
                        }
                    )
                    return
                _merge_source(src_name, src_priv, sub)

        try:
            await asyncio.gather(
                *(_scan_one(n, p, s) for n, p, s in self.sources)
            )
        finally:
            self.busy = False

    def read_page_bytes(self, book: BookEntry, index: int) -> bytes:
        sub = self.path_lib.get(book.path)
        if sub is None:
            raise KeyError("书目所属书库已断开。")
        return sub.read_page_bytes(book, index)

    def read_page_response(self, book: BookEntry, index: int) -> web.Response:
        data = self.read_page_bytes(book, index)
        mime = detect_image_mime(data)
        return web.Response(body=data, content_type=f"image/{mime}")
