"""Document reading (TXT/MD/DOC/DOCX/PDF/EPUB), editing, TOC/search, assets, and backups."""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import posixpath
import threading
import urllib.parse
import zipfile
from collections import OrderedDict
from typing import Any

import pymupdf as pdf
from aiohttp import web
from lxml import etree as ET
from PIL import Image, features

from moyu.accounts import AccountService, fail
from moyu.config import Config
from moyu.convert import office
from moyu.library import Library, detect_image_mime
from moyu.storage import backup_name_pattern

_PDF_HAS_WEBP = bool(features.check("webp"))
_PDF_PAGE_CACHE_MAX = 40

logger = logging.getLogger("moyu.documents")

MAX_DOC_BYTES = 32 * 1024 * 1024
MAX_TXT_BYTES = 3 * 1024 * 1024
MAX_DOCX_UNCOMPRESSED = 100 * 1024 * 1024
MAX_EPUB_UNCOMPRESSED = 100 * 1024 * 1024
MAX_EPUB_ASSET_BYTES = 16 * 1024 * 1024

EDITABLE_EXTS = ("doc", "docx", "txt", "md")
PLAIN_TEXT_EXTS = ("txt", "md")

_XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
_BLOCK_TAGS = frozenset(
    {"p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "li", "blockquote", "pre", "tr"}
)
_SKIP_TAGS = frozenset({"script", "style", "head", "title"})


def digest(raw: bytes) -> str:
    """Return SHA-256 hex digest of raw document bytes."""
    return hashlib.sha256(raw).hexdigest()


def read_doc_bytes(lib: Library, path: str, max_bytes: int = MAX_DOC_BYTES) -> bytes:
    """Read a document from the active storage backend enforcing *max_bytes*."""
    return lib.backend_for_path(path).read_bytes(path, max_bytes)


def commit_doc_bytes(
    lib: Library,
    path: str,
    old: bytes,
    data: bytes,
    max_bytes: int = MAX_DOC_BYTES,
) -> str:
    """Atomically write updated document bytes with a hidden .bak backup."""
    return lib.backend_for_path(path).commit_bytes(path, old, data, max_bytes)


def decode_text(raw: bytes, max_bytes: int = MAX_TXT_BYTES) -> tuple[str, str]:
    """Decode plain-text bytes detecting UTF-16 BOM, UTF-8 BOM, UTF-8, or GB18030."""
    if len(raw) > max_bytes:
        raise ValueError(f"TXT/MD 编辑上限为 {max_bytes // (1024 * 1024)} MiB。")
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        candidates = ("utf-16",)
    elif raw.startswith(b"\xef\xbb\xbf"):
        candidates = ("utf-8-sig",)
    else:
        candidates = ("utf-8", "gb18030")
    for encoding in candidates:
        try:
            return raw.decode(encoding), encoding
        except UnicodeError:
            continue
    raise ValueError("未识别文本编码。")


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


def _resolve_epub_href(base_dir: str, href: str) -> str | None:
    if not href:
        return None
    lower = href.strip().lower()
    if lower.startswith(("http://", "https://", "data:", "mailto:")):
        return None
    decoded = urllib.parse.unquote(href.split("#", 1)[0].split("?", 1)[0])
    if not decoded or "\x00" in decoded:
        return None
    joined = posixpath.normpath(posixpath.join(base_dir, decoded)) if base_dir else posixpath.normpath(decoded)
    if joined.startswith(("../", "/")) or joined == "..":
        return None
    return joined


def _extract_img_src(elem: ET._Element) -> str:
    tag = _local_name(elem.tag)
    if tag == "img":
        return elem.get("src") or ""
    if tag == "image":
        return elem.get("href") or elem.get("{http://www.w3.org/1999/xlink}href") or ""
    return ""


def _extract_html_blocks(
    raw_html: bytes, chapter_dir: str, valid_names: set[str]
) -> tuple[str, list[dict[str, str]], str]:
    parser = ET.HTMLParser(encoding="utf-8", remove_comments=True, recover=True)
    root = ET.fromstring(raw_html, parser)
    if root is None:
        return "", [], ""

    page_title = ""
    for elem in root.iter():
        tag = _local_name(elem.tag)
        if tag in ("title", "h1", "h2") and elem.text and elem.text.strip():
            page_title = elem.text.strip()[:120]
            if tag in ("h1", "h2"):
                break

    blocks: list[dict[str, str]] = []
    paragraphs: list[str] = []

    def _emit_image(elem: ET._Element) -> None:
        src = _extract_img_src(elem)
        resolved = _resolve_epub_href(chapter_dir, src)
        if resolved and resolved in valid_names:
            blocks.append({"t": "img", "src": resolved})

    def _walk(node: ET._Element) -> None:
        tag = _local_name(node.tag)
        if tag in _SKIP_TAGS:
            return
        if tag in ("img", "image"):
            _emit_image(node)
            return
        if tag in _BLOCK_TAGS:
            has_child_block = any(_local_name(child.tag) in _BLOCK_TAGS for child in node)
            if not has_child_block:
                chunks: list[str] = []
                for sub in node.iter():
                    sub_tag = _local_name(sub.tag)
                    if sub_tag in _SKIP_TAGS:
                        continue
                    if sub_tag in ("img", "image"):
                        _emit_image(sub)
                        continue
                    if sub_tag == "br":
                        chunks.append("\n")
                    if sub.text:
                        chunks.append(sub.text)
                    if sub is not node and sub.tail:
                        chunks.append(sub.tail)
                text = "".join(chunks).strip()
                if text:
                    paragraphs.append(text)
                    blocks.append({"t": "p", "v": text})
                return
        for child in node:
            _walk(child)

    body = None
    for elem in root.iter():
        if _local_name(elem.tag) == "body":
            body = elem
            break
    _walk(body if body is not None else root)
    return page_title, blocks, "\n\n".join(paragraphs)


def parse_epub(raw: bytes) -> dict[str, Any]:
    """Parse EPUB archive into ordered text & embedded image chapter blocks."""
    xml_parser = ET.XMLParser(resolve_entities=False, no_network=True, huge_tree=False)
    with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
        total_size = sum(info.file_size for info in zf.infolist())
        if total_size > MAX_EPUB_UNCOMPRESSED:
            raise ValueError("解压后的 EPUB 文件超过 100 MiB。")

        container_xml = ET.fromstring(zf.read("META-INF/container.xml"), xml_parser)
        rootfiles = container_xml.xpath("//*[local-name()='rootfile']/@full-path")
        if not rootfiles:
            raise ValueError("无效的 EPUB 结构（缺少 rootfile）。")
        opf_path = _resolve_epub_href("", str(rootfiles[0]))
        if not opf_path:
            raise ValueError("无效的 EPUB 结构（rootfile 路径非法）。")
        opf_dir = posixpath.dirname(opf_path)

        opf = ET.fromstring(zf.read(opf_path), xml_parser)

        def _first_text(xpath: str) -> str:
            vals = opf.xpath(xpath)
            return vals[0].strip() if vals and vals[0] else ""

        title = _first_text("//*[local-name()='metadata']/*[local-name()='title']/text()")
        author = _first_text("//*[local-name()='metadata']/*[local-name()='creator']/text()")

        names_set = set(zf.namelist())
        manifest: dict[str, tuple[str, str]] = {}
        for item in opf.xpath("//*[local-name()='manifest']/*[local-name()='item']"):
            item_id = item.get("id")
            href = item.get("href")
            if not item_id or not href:
                continue
            decoded_href = urllib.parse.unquote(href.split("#", 1)[0])
            full = posixpath.normpath(posixpath.join(opf_dir, decoded_href)) if opf_dir else decoded_href
            manifest[item_id] = (full, (item.get("media-type") or "").lower())

        toc_labels: dict[str, str] = {}
        for full_path, media_type in manifest.values():
            if media_type == "application/x-dtbncx+xml" and full_path in names_set:
                try:
                    ncx = ET.fromstring(zf.read(full_path), xml_parser)
                    ncx_dir = posixpath.dirname(full_path)
                    for nav in ncx.xpath("//*[local-name()='navPoint']"):
                        label_vals = nav.xpath(
                            "./*[local-name()='navLabel']/*[local-name()='text']/text()"
                        )
                        src_vals = nav.xpath("./*[local-name()='content']/@src")
                        if label_vals and src_vals:
                            resolved = _resolve_epub_href(ncx_dir, str(src_vals[0]))
                            if resolved:
                                toc_labels.setdefault(resolved, label_vals[0].strip())
                except Exception:
                    pass

        spine_ids = opf.xpath("//*[local-name()='spine']/*[local-name()='itemref']/@idref")
        chapters: list[dict[str, Any]] = []
        for idx, item_id in enumerate(spine_ids, start=1):
            entry = manifest.get(str(item_id))
            if not entry:
                continue
            chapter_path, _media = entry
            if chapter_path not in names_set:
                continue
            ch_dir = posixpath.dirname(chapter_path)
            ch_title, ch_blocks, ch_text = _extract_html_blocks(
                zf.read(chapter_path), ch_dir, names_set
            )
            if not ch_blocks:
                continue
            final_title = toc_labels.get(chapter_path) or ch_title or f"第 {idx} 章"
            chapters.append({"title": final_title, "text": ch_text, "blocks": ch_blocks})

    if not chapters:
        raise ValueError("EPUB 中没有可显示的章节内容。")
    return {
        "version": digest(raw),
        "kind": "epub",
        "title": title,
        "author": author,
        "chapters": chapters,
    }


def read_epub_asset(raw: bytes, asset_path: str) -> tuple[bytes, str]:
    """Read an embedded image from an EPUB archive safely."""
    norm = _resolve_epub_href("", asset_path)
    if not norm:
        raise ValueError("无效的资源路径。")
    with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
        try:
            info = zf.getinfo(norm)
        except KeyError as exc:
            raise FileNotFoundError("资源不存在。") from exc
        if info.file_size > MAX_EPUB_ASSET_BYTES:
            raise ValueError("图片超过大小上限。")
        with zf.open(info, "r") as fh:
            data = fh.read(MAX_EPUB_ASSET_BYTES + 1)
    if len(data) > MAX_EPUB_ASSET_BYTES:
        raise ValueError("图片超过大小上限。")
    mime = detect_image_mime(data)
    return data, f"image/{mime}"


def search_pdf(
    raw: bytes, query: str, render_lock: threading.Lock, max_hits: int = 100
) -> list[dict[str, Any]]:
    """Search a PDF for *query* and return per-page match counts and snippets."""
    needle = query.strip()
    if not needle:
        return []
    hits: list[dict[str, Any]] = []
    with render_lock, pdf.open(stream=raw, filetype="pdf") as doc:
        for idx in range(len(doc)):
            page = doc[idx]
            rects = page.search_for(needle)
            if not rects:
                continue
            text = page.get_text("text") or ""
            pos = text.lower().find(needle.lower())
            if pos >= 0:
                start = max(0, pos - 24)
                end = min(len(text), pos + len(needle) + 36)
                snippet = text[start:end].replace("\n", " ").strip()
            else:
                snippet = needle
            hits.append({"page": idx + 1, "count": len(rects), "snippet": snippet})
            if len(hits) >= max_hits:
                break
    return hits


def process_word_xml(raw: bytes, changes: list[str] | None = None) -> list[str] | bytes:
    """Extract paragraph text from DOCX XML, or apply paragraph-preserving edits."""
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        total_size = sum(info.file_size for info in archive.infolist())
        if total_size > MAX_DOCX_UNCOMPRESSED:
            raise ValueError("解压后的文件超过 100 MiB。")
        xml_bytes = archive.read("word/document.xml")
        parser = ET.XMLParser(resolve_entities=False, no_network=True, huge_tree=False)
        root = ET.fromstring(xml_bytes, parser)
        ns = {"w": root.nsmap["w"]}
        groups = [
            p.xpath("./w:r/w:t | ./w:hyperlink/w:r/w:t", namespaces=ns)
            for p in root.xpath("//w:body//w:p", namespaces=ns)
        ]
        groups = [group for group in groups if group]
        lines = ["".join(node.text or "" for node in group) for group in groups]

        if changes is None:
            return lines

        if not isinstance(changes, list) or len(changes) != len(lines):
            raise ValueError("段落数量已变化，请重新打开。")
        if any(name.startswith("_xmlsignatures/") for name in archive.namelist()):
            raise ValueError("不支持修改已签名文档。")

        for orig, updated, group in zip(lines, changes, groups):
            if orig == updated:
                continue
            if not isinstance(updated, str) or "\n" in updated:
                raise ValueError("请在原段落内修改文字。")
            remaining = updated
            for idx, node in enumerate(group):
                chunk_len = (
                    len(node.text or "") if idx < len(group) - 1 else len(remaining)
                )
                node.text, remaining = remaining[:chunk_len], remaining[chunk_len:]
                node.set(_XML_SPACE, "preserve")

        buf = io.BytesIO()
        new_xml = ET.tostring(
            root, encoding="UTF-8", xml_declaration=True, standalone=True
        )
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as out:
            for name in archive.namelist():
                out.writestr(
                    name, new_xml if name == "word/document.xml" else archive.read(name)
                )
        return buf.getvalue()


def prepare_document(
    raw: bytes,
    ext: str,
    render_lock: threading.Lock,
    socket_path: str | None = None,
    max_txt_bytes: int = MAX_TXT_BYTES,
) -> tuple[dict[str, Any], bytes | None]:
    """Prepare metadata and optional raw/PDF preview bytes for a document."""
    if ext == "epub":
        return parse_epub(raw), raw
    meta: dict[str, Any] = {"version": digest(raw), "kind": ext}
    if ext in PLAIN_TEXT_EXTS:
        meta["text"], meta["encoding"] = decode_text(raw, max_txt_bytes)
        return meta, None
    if ext in ("doc", "docx"):
        docx_data = office(raw, "doc", "docx", socket_path) if ext == "doc" else raw
        meta["lines"] = process_word_xml(docx_data)
        try:
            raw = office(docx_data, "docx", "pdf", socket_path)
        except Exception:
            return meta, None
    with render_lock, pdf.open(stream=raw, filetype="pdf") as doc:
        if doc.needs_pass:
            raise ValueError("暂不支持加密 PDF。")
        meta["pages"] = len(doc)
        if ext == "pdf":
            raw_toc = doc.get_toc(simple=True) or []
            meta["toc"] = [
                {"level": int(lvl), "title": str(title).strip()[:120], "page": int(pg)}
                for lvl, title, pg in raw_toc[:500]
                if isinstance(pg, int) and 1 <= pg <= len(doc)
            ]
    return meta, raw


def render_pdf_page(raw: bytes, page_index: int, render_lock: threading.Lock) -> bytes:
    """Render a single PDF page to PNG bytes (max dimension 1800px)."""
    with render_lock, pdf.open(stream=raw, filetype="pdf") as doc:
        if not 0 <= page_index < len(doc):
            raise IndexError("页码超出范围。")
        page = doc[page_index]
        scale = 1800 / max(page.rect.width, page.rect.height)
        return page.get_pixmap(matrix=pdf.Matrix(scale, scale)).tobytes("png")


def render_pdf_page_fast(
    raw: bytes, page_index: int, render_lock: threading.Lock
) -> tuple[bytes, str]:
    """Render a PDF page directly to WebP (skipping intermediate PNG encode/decode)."""
    with render_lock, pdf.open(stream=raw, filetype="pdf") as doc:
        if not 0 <= page_index < len(doc):
            raise IndexError("页码超出范围。")
        page = doc[page_index]
        scale = 1800 / max(page.rect.width, page.rect.height)
        pix = page.get_pixmap(matrix=pdf.Matrix(scale, scale), alpha=False)
    if _PDF_HAS_WEBP:
        try:
            im = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
            buf = io.BytesIO()
            im.save(buf, "WEBP", quality=85, method=1)
            return buf.getvalue(), "image/webp"
        except Exception:
            pass
    return pix.tobytes("png"), "image/png"


def get_pdf_annotations(
    raw: bytes, page_index: int, render_lock: threading.Lock
) -> list[str]:
    """Return text annotation contents for a PDF page."""
    with render_lock, pdf.open(stream=raw, filetype="pdf") as doc:
        if not 0 <= page_index < len(doc):
            raise IndexError("页码超出范围。")
        page = doc[page_index]
        return [a.info["content"] for a in page.annots() if a.info.get("content")]


def modify_document(
    raw: bytes,
    ext: str,
    payload: dict[str, Any],
    socket_path: str | None = None,
    max_txt_bytes: int = MAX_TXT_BYTES,
) -> bytes:
    """Apply validated user edits to TXT, MD, DOCX, or DOC bytes."""
    if ext in PLAIN_TEXT_EXTS:
        prev, encoding = decode_text(raw, max_txt_bytes)
        new_text = payload.get("text")
        if not isinstance(new_text, str):
            raise ValueError("无效的文本内容。")
        normalized = new_text.replace("\r\n", "\n")
        if "\r\n" in prev:
            normalized = normalized.replace("\n", "\r\n")
        result = normalized.encode(encoding)
        decode_text(result, max_txt_bytes)
        return result
    if ext in ("doc", "docx"):
        base = office(raw, "doc", "docx", socket_path) if ext == "doc" else raw
        lines = payload.get("lines")
        updated = process_word_xml(base, lines)
        assert isinstance(updated, bytes)
        if process_word_xml(updated) != lines:
            raise ValueError("文档校验失败。")
        return office(updated, "docx", "doc", socket_path) if ext == "doc" else updated
    raise ValueError("该格式仅可查看。")


class DocumentService:
    """Coordinates async document reads, previews, assets, search, writes, and backups."""

    def __init__(self, accounts: AccountService, config: Config) -> None:
        self.accounts = accounts
        self.config = config
        self.lock = asyncio.Lock()
        self.render_lock = threading.Lock()
        self._pdf_page_cache: OrderedDict[tuple[int, str, int], tuple[bytes, str]] = OrderedDict()

    def evict_lib_cache(self, lib_id: int) -> None:
        for ck in [k for k in self._pdf_page_cache if k[0] == lib_id]:
            self._pdf_page_cache.pop(ck, None)

    def _is_blocked_private(self, request: web.Request, key: str) -> bool:
        if request["a"].get("private_mode"):
            return False
        row = self.accounts.db.execute(
            "SELECT 1 FROM private_items WHERE owner = ? AND item = ?",
            (request["u"]["name"], key),
        ).fetchone()
        return row is not None

    async def handle_epub_asset(self, request: web.Request) -> web.Response:
        lib: Library = request["lib"]
        key = request.match_info["key"]
        if self._is_blocked_private(request, key):
            return fail("文档不存在。", 404)
        asset_path = request.query.get("path", "")
        preview_key, preview_raw = getattr(lib, "preview", ("", None))
        if preview_key != key or not preview_raw:
            return fail("请重新打开 EPUB。", 404)
        try:
            data, content_type = await asyncio.to_thread(
                read_epub_asset, preview_raw, asset_path
            )
            if request["a"].get("private_mode"):
                return web.Response(
                    body=data,
                    content_type=content_type,
                    headers={"Cache-Control": "no-store"},
                )
            etag = f'W/"e-{key}-{hashlib.sha256(asset_path.encode()).hexdigest()[:12]}-{len(data)}"'
            if request.headers.get("If-None-Match") == etag:
                return web.Response(
                    status=304,
                    headers={"ETag": etag, "Cache-Control": "private, max-age=3600"},
                )
            return web.Response(
                body=data,
                content_type=content_type,
                headers={"ETag": etag, "Cache-Control": "private, max-age=3600"},
            )
        except (FileNotFoundError, ValueError):
            return fail("图片读取失败。", 404)

    async def handle_pdf_search(self, request: web.Request) -> web.Response:
        lib: Library = request["lib"]
        key = request.match_info["key"]
        if self._is_blocked_private(request, key):
            return fail("文档不存在。", 404)
        query = request.query.get("q", "").strip()
        if not query or len(query) > 80:
            return fail("请输入 1 至 80 字的搜索关键词。", 400)
        preview_key, preview_raw = getattr(lib, "preview", ("", None))
        if preview_key != key or not preview_raw:
            return fail("请重新打开 PDF。", 404)
        hits = await asyncio.to_thread(search_pdf, preview_raw, query, self.render_lock)
        return web.json_response({"hits": hits})

    async def handle_backups(self, request: web.Request) -> web.Response:
        lib: Library = request["lib"]
        key = request.match_info["key"]
        if self._is_blocked_private(request, key):
            return fail("文档不存在。", 404)
        if key not in lib.docs:
            return fail("文档已变化，请刷新。", 404)
        path = lib.docs[key]
        ext = path.rsplit(".", 1)[1].lower()
        if ext not in EDITABLE_EXTS:
            return fail("该格式不支持备份管理。", 403)
        if not (request["u"]["admin"] or request["u"]["editor"]):
            return fail("需要编辑权限。", 403)

        backend = lib.backend_for(key)
        try:
            if request.method == "GET":
                backups = await asyncio.to_thread(backend.list_backups, path)
                return web.json_response({"backups": backups})

            try:
                payload = await request.json()
                if not isinstance(payload, dict):
                    raise ValueError()
            except Exception:
                return fail("请求体必须是有效的 JSON 对象。", 400)

            action = str(payload.get("action", "")).strip()
            name = str(payload.get("name", "")).strip()
            pattern = backup_name_pattern(backend.basename(path))
            if not pattern.match(name):
                return fail("无效的备份文件名。", 400)

            backup_path = backend.join(backend.dirname(path), name)
            async with self.lock:
                if action == "delete":
                    await asyncio.to_thread(backend.delete_file, backup_path)
                    backups = await asyncio.to_thread(backend.list_backups, path)
                    return web.json_response({"backups": backups})
                if action == "restore":
                    bak_data = await asyncio.to_thread(
                        read_doc_bytes, lib, backup_path, self.config.max_doc_bytes
                    )
                    cur_data = await asyncio.to_thread(
                        read_doc_bytes, lib, path, self.config.max_doc_bytes
                    )
                    if bak_data == cur_data:
                        return fail("该备份内容与当前文档完全一致。")
                    safety_bak = await asyncio.to_thread(
                        commit_doc_bytes,
                        lib,
                        path,
                        cur_data,
                        bak_data,
                        self.config.max_doc_bytes,
                    )
                    return web.json_response({"backup": safety_bak})
                return fail("未知操作。", 400)
        except ValueError as exc:
            return fail(str(exc)[:130])
        except Exception as exc:
            logger.warning("Backup operation failed: %s", type(exc).__name__)
            return fail("备份操作失败，请检查存储权限。", 422)

    async def handle_document(self, request: web.Request) -> web.Response:
        lib: Library = request["lib"]
        key = request.match_info["key"]
        if self._is_blocked_private(request, key):
            return fail("文档不存在。", 404)
        if key not in lib.docs:
            return fail("文档已变化，请刷新。", 404)
        path = lib.docs[key]
        ext = path.rsplit(".", 1)[1].lower()
        socket_path = self.config.office_socket

        try:
            if request.method == "POST":
                if ext == "epub":
                    return fail("EPUB 仅可查看。", 403)
                if ext not in EDITABLE_EXTS:
                    return fail("PDF 仅可查看。", 403)
                if not (request["u"]["admin"] or request["u"]["editor"]):
                    return fail("此账号只能查看。", 403)
                try:
                    payload = await request.json()
                    if not isinstance(payload, dict):
                        raise ValueError("无效的请求数据。")
                except Exception:
                    return fail("请求体必须是有效的 JSON 对象。", 400)

                async with self.lock:
                    raw = await asyncio.to_thread(
                        read_doc_bytes, lib, path, self.config.max_doc_bytes
                    )
                    if digest(raw) != payload.get("version"):
                        return fail(
                            "其他人已修改文件，本次未保存。请保留修改后重新打开。", 409
                        )
                    updated = await asyncio.to_thread(
                        modify_document,
                        raw,
                        ext,
                        payload,
                        socket_path,
                        self.config.max_txt_bytes,
                    )
                    user = self.accounts.get_user(request["u"]["name"])
                    if (
                        not user
                        or not user["active"]
                        or not (user["admin"] or user["editor"])
                        or lib.closed
                    ):
                        return fail("权限已变化。", 403)
                    backup_name = await asyncio.to_thread(
                        commit_doc_bytes,
                        lib,
                        path,
                        raw,
                        updated,
                        self.config.max_doc_bytes,
                    )
                    return web.json_response({"backup": backup_name})

            if "page" in request.match_info:
                preview_key, preview_raw = getattr(lib, "preview", ("", None))
                if preview_key != key or not preview_raw:
                    return fail("请重新打开文档。", 404)
                page_index = int(request.match_info["page"]) - 1
                if "notes" in request.query:
                    notes = await asyncio.to_thread(
                        get_pdf_annotations, preview_raw, page_index, self.render_lock
                    )
                    return web.json_response({"notes": notes})
                ck = (id(lib), key, page_index)
                cached = self._pdf_page_cache.get(ck)
                if cached is not None:
                    self._pdf_page_cache.move_to_end(ck)
                    body, mime = cached
                else:
                    body, mime = await asyncio.to_thread(
                        render_pdf_page_fast, preview_raw, page_index, self.render_lock
                    )
                    self._pdf_page_cache[ck] = (body, mime)
                    self._pdf_page_cache.move_to_end(ck)
                    while len(self._pdf_page_cache) > _PDF_PAGE_CACHE_MAX:
                        self._pdf_page_cache.popitem(last=False)

                if request["a"].get("private_mode"):
                    return web.Response(
                        body=body,
                        content_type=mime,
                        headers={"Cache-Control": "no-store"},
                    )
                etag = f'W/"p-{key}-{page_index}-{len(body)}"'
                if request.headers.get("If-None-Match") == etag:
                    return web.Response(
                        status=304,
                        headers={"ETag": etag, "Cache-Control": "private, max-age=3600"},
                    )
                return web.Response(
                    body=body,
                    content_type=mime,
                    headers={"ETag": etag, "Cache-Control": "private, max-age=3600"},
                )

            async with self.lock:
                raw = await asyncio.to_thread(
                    read_doc_bytes, lib, path, self.config.max_doc_bytes
                )
                meta, preview = await asyncio.to_thread(
                    prepare_document,
                    raw,
                    ext,
                    self.render_lock,
                    socket_path,
                    self.config.max_txt_bytes,
                )
                lib_id = id(lib)
                for old_ck in [k for k in self._pdf_page_cache if k[0] == lib_id and k[1] != key]:
                    self._pdf_page_cache.pop(old_ck, None)
                lib.preview = (key, preview)
                return web.json_response(meta)
        except IndexError:
            return fail("页码超出范围。", 404)
        except ValueError as exc:
            return fail(str(exc)[:130])
        except Exception as exc:
            logger.warning("Document operation failed: %s", type(exc).__name__)
            return fail("无法处理文档。请检查文件格式、存储权限或文件锁定状态。", 422)
