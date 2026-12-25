"""Tests for LocalBackend (folders + ZIP/CBZ + symlink safety) and WebDAVBackend."""

from __future__ import annotations

import asyncio
import io
import ipaddress
import tempfile
import unittest
import urllib.parse
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

from aiohttp import web
from aiohttp.test_utils import TestServer
from PIL import Image

from moyu.library import Library
from moyu.storage import LocalBackend, WebDAVBackend


def _make_jpeg_bytes(color: str = "blue") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 96), color).save(buf, "JPEG")
    return buf.getvalue()


def _make_cbz_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("1.jpg", _make_jpeg_bytes("red"))
        zf.writestr("2.jpg", _make_jpeg_bytes("green"))
        zf.writestr("10.jpg", _make_jpeg_bytes("blue"))
        zf.writestr("__MACOSX/._1.jpg", b"junk")
    return buf.getvalue()


class TestLocalBackend(unittest.IsolatedAsyncioTestCase):
    async def test_scan_archive_and_atomic_edit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "lib"
            book_dir = root / "Comic Folder"
            book_dir.mkdir(parents=True)
            (book_dir / "01.jpg").write_bytes(_make_jpeg_bytes("red"))
            (root / "Sample [日本語].cbz").write_bytes(_make_cbz_bytes())
            (root / "note.txt").write_text("初始内容", encoding="utf-8")

            backend = LocalBackend(root)
            lib = Library(backend)
            try:
                first = backend.list_dir(lib.path)
                self.assertTrue(any(e.name == "note.txt" for e in first))

                scan_first = lib.folder(lib.path)
                await lib.scan(scan_first)

                self.assertEqual(len(lib.books), 2)
                self.assertEqual(len(lib.docs), 1)

                archive_key = next(
                    k for k, b in lib.books.items() if b.kind == "archive"
                )
                archive_book = lib.books[archive_key]
                self.assertEqual(archive_book.files, ["1.jpg", "2.jpg", "10.jpg"])
                self.assertEqual(lib.parsed[archive_key]["lang"], "日本語")
                img = lib.read_page_response(archive_book, 3)
                self.assertEqual(img.content_type, "image/jpeg")

                doc_path = next(iter(lib.docs.values()))
                old = backend.read_bytes(doc_path, 1024 * 1024)
                bak = backend.commit_bytes(doc_path, old, "已修改".encode("utf-8"), 1024 * 1024)
                self.assertTrue(bak.endswith(".bak"))
                self.assertEqual((root / "note.txt").read_text(encoding="utf-8"), "已修改")
                self.assertEqual((root / bak).read_text(encoding="utf-8"), "初始内容")

                backups = backend.list_backups(doc_path)
                self.assertEqual(len(backups), 1)
                self.assertEqual(backups[0]["name"], bak)
                backend.delete_file(backend.join(backend.dirname(doc_path), bak))
                self.assertEqual(backend.list_backups(doc_path), [])

                # Traversal blocked
                with self.assertRaises(ValueError):
                    backend.join(backend.root_path, "../escape")
            finally:
                lib.disconnect()


class TestWebDAVBackend(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.files: dict[str, bytes] = {
            "/comics/hello.txt": b"dav-hello",
            "/comics/Vol1 [English]/1.jpg": _make_jpeg_bytes("red"),
            "/comics/Vol1 [English]/2.jpg": _make_jpeg_bytes("green"),
        }
        self.dirs = {"/comics/", "/comics/Vol1 [English]/"}

        async def dav_handler(request: web.Request) -> web.Response:
            path = urllib.parse.unquote(request.path)
            if request.method == "PROPFIND":
                target = path if path.endswith("/") else path + "/"
                if target not in self.dirs:
                    return web.Response(status=404)
                children = set()
                for d in self.dirs:
                    if d != target and d.startswith(target):
                        rest = d[len(target) :].strip("/")
                        if rest and "/" not in rest:
                            children.add((target + rest + "/", True))
                for f in self.files:
                    if f.startswith(target):
                        rest = f[len(target) :]
                        if rest and "/" not in rest:
                            children.add((f, False))
                items_xml = [
                    f'<d:response><d:href>{escape(urllib.parse.quote(target, safe="/"))}</d:href>'
                    "<d:propstat><d:prop><d:resourcetype><d:collection/></d:resourcetype></d:prop></d:propstat></d:response>"
                ]
                for href, is_dir in sorted(children):
                    rt = "<d:collection/>" if is_dir else ""
                    items_xml.append(
                        f'<d:response><d:href>{escape(urllib.parse.quote(href, safe="/"))}</d:href>'
                        f"<d:propstat><d:prop><d:resourcetype>{rt}</d:resourcetype></d:prop></d:propstat></d:response>"
                    )
                body = (
                    '<?xml version="1.0" encoding="utf-8"?>'
                    '<d:multistatus xmlns:d="DAV:">'
                    + "".join(items_xml)
                    + "</d:multistatus>"
                )
                return web.Response(status=207, text=body, content_type="application/xml")

            if request.method == "GET":
                if path not in self.files:
                    return web.Response(status=404)
                return web.Response(body=self.files[path])

            if request.method == "PUT":
                self.files[path] = await request.read()
                return web.Response(status=201)

            if request.method == "MOVE":
                dest_raw = request.headers.get("Destination", "")
                dest_path = urllib.parse.unquote(urllib.parse.urlsplit(dest_raw).path)
                if path not in self.files:
                    return web.Response(status=404)
                self.files[dest_path] = self.files.pop(path)
                return web.Response(status=204)

            if request.method == "DELETE":
                self.files.pop(path, None)
                return web.Response(status=204)

            return web.Response(status=405)

        self.app = web.Application()
        self.app.router.add_route("*", "/{tail:.*}", dav_handler)
        self.server = TestServer(self.app)
        await self.server.start_server()
        self.base_url = f"http://127.0.0.1:{self.server.port}/comics/"

    async def asyncTearDown(self) -> None:
        await self.server.close()

    async def test_webdav_scan_read_and_commit(self) -> None:
        backend = WebDAVBackend(self.base_url, "user", "pass", verify_tls=False)
        lib = Library(backend)
        try:
            first = await asyncio.to_thread(lib.folder, lib.path)
            await lib.scan(first)

            self.assertEqual(len(lib.books), 1)
            self.assertEqual(len(lib.docs), 1)
            book_key, book_entry = next(iter(lib.books.items()))
            self.assertEqual(lib.parsed[book_key]["lang"], "English")

            resp = await asyncio.to_thread(lib.read_page_response, book_entry, 1)
            self.assertEqual(resp.content_type, "image/jpeg")

            doc_path = next(iter(lib.docs.values()))
            old = await asyncio.to_thread(backend.read_bytes, doc_path, 1024 * 1024)
            self.assertEqual(old, b"dav-hello")
            bak_name = await asyncio.to_thread(
                backend.commit_bytes, doc_path, old, b"dav-updated", 1024 * 1024
            )
            self.assertEqual(self.files["/comics/hello.txt"], b"dav-updated")
            self.assertEqual(self.files["/comics/" + bak_name], b"dav-hello")

            backups = await asyncio.to_thread(backend.list_backups, doc_path)
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0]["name"], bak_name)
            bak_url = backend.join(backend.dirname(doc_path), bak_name)
            await asyncio.to_thread(backend.delete_file, bak_url)
            self.assertEqual(await asyncio.to_thread(backend.list_backups, doc_path), [])
        finally:
            lib.disconnect()


if __name__ == "__main__":
    unittest.main()
