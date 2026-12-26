"""Tests for read/write performance, concurrency safety, and injection/SSRF hardening."""

from __future__ import annotations

import asyncio
import concurrent.futures
import io
import ipaddress
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from moyu import shelves as shelves_mod
from moyu.archives import _safe_member_name
from moyu.config import Config
from moyu.db import Database
from moyu.documents import parse_epub
from moyu.library import CompositeLibrary, Library
from moyu.server import ACCOUNTS_KEY, create_app
from moyu.storage import LocalBackend, SMBBackend, WebDAVBackend
from moyu.translate import _validate_http_url


def _make_jpeg(color: str) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (120, 160), color).save(buf, "JPEG")
    return buf.getvalue()


class TestSecurityAndPerf(unittest.IsolatedAsyncioTestCase):
    def test_sqlite_pragmas_and_indexes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp))
            try:
                sync_val = db.execute("PRAGMA synchronous").fetchone()[0]
                fk_val = db.execute("PRAGMA foreign_keys").fetchone()[0]
                self.assertEqual(sync_val, 1)  # NORMAL
                self.assertEqual(fk_val, 1)
                idx_names = {
                    row[1] for row in db.execute("PRAGMA index_list('library_sources')")
                }
                self.assertIn("idx_library_sources_lib", idx_names)
                cat_idx = {row[1] for row in db.execute("PRAGMA index_list('catalog')")}
                self.assertIn("idx_catalog_owner_shelf", cat_idx)
                prog_idx = {row[1] for row in db.execute("PRAGMA index_list('progress')")}
                self.assertIn("idx_progress_owner_priv", prog_idx)
            finally:
                db.close()

    def test_injection_and_ssrf_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            local = LocalBackend(Path(tmp))
            try:
                for bad in ("../evil", "a/b", "a\\b", "x\r\ny", "x\x00y", "."):
                    with self.assertRaises(ValueError):
                        local.join(local.root_path, bad)
            finally:
                local.close()

        smb = SMBBackend(r"\\192.168.1.10\share", "u", "p")
        try:
            for bad in ("../evil", "a\\b", "bad\r\nheader"):
                with self.assertRaises(ValueError):
                    smb.join(smb.root_path, bad)
        finally:
            smb.close()

        dav = WebDAVBackend("http://192.168.1.10:8080/dav/", "u", "p")
        try:
            for bad in ("../evil", "a/b", "bad\r\nheader"):
                with self.assertRaises(ValueError):
                    dav.join(dav.root_path, bad)
            with self.assertRaises(ValueError):
                dav._request("GET", "http://192.168.1.10:8080/dav/", extra_headers={"X-Bad": "a\r\nb"})
        finally:
            dav.close()

        for bad_member in ("../a.jpg", "/abs.jpg", "-flag.jpg", "C:/win.jpg", "a\x00b.jpg", "a\nb.jpg"):
            with self.assertRaises(ValueError):
                _safe_member_name(bad_member)

        # Translation URL SSRF & smuggling checks
        for bad_url in (
            "http://169.254.169.254/latest/meta-data",
            "http://user:pass@127.0.0.1:1188/translate",
            "http://127.0.0.1:1188/translate\r\nX-Inject: 1",
            "http://127.0.0.1:1188/translate with space",
        ):
            with self.assertRaises(ValueError):
                _validate_http_url(bad_url)
        self.assertEqual(
            _validate_http_url("http://192.168.1.50:1188/translate"),
            "http://192.168.1.50:1188/translate",
        )

        # Malicious EPUB container.xml path traversal
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(
                "META-INF/container.xml",
                '<?xml version="1.0"?><container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                '<rootfiles><rootfile full-path="../../etc/passwd"/></rootfiles></container>',
            )
        with self.assertRaises(ValueError):
            parse_epub(buf.getvalue())

    def test_local_zip_pool_concurrent_and_invalidation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cbz = root / "book.cbz"
            p1 = _make_jpeg("blue")
            p2 = _make_jpeg("green")
            with zipfile.ZipFile(cbz, "w") as zf:
                zf.writestr("1.jpg", p1)
                zf.writestr("2.jpg", p2)

            backend = LocalBackend(root)
            try:
                arc_path = backend.join(backend.root_path, "book.cbz")

                def read_page(name: str) -> bytes:
                    with backend.open_archive_handle(arc_path, 10_000_000) as h:
                        return h.read_member(name, 10_000_000)

                with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                    results = list(pool.map(read_page, ["1.jpg", "2.jpg"] * 12))
                for idx, blob in enumerate(results):
                    self.assertEqual(blob, p1 if idx % 2 == 0 else p2)
                self.assertEqual(len(backend._zip_pool), 1)

                # Overwrite archive with different content -> pool auto-invalidates
                p3 = _make_jpeg("yellow")
                with zipfile.ZipFile(cbz, "w") as zf:
                    zf.writestr("1.jpg", p3)
                    zf.writestr("2.jpg", p2)
                    zf.writestr("3.jpg", p1)
                self.assertEqual(read_page("1.jpg"), p3)
            finally:
                backend.close()
                self.assertEqual(len(backend._zip_pool), 0)

    async def test_etag_caching_private_nostore_and_single_flight_thumbs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            lib_dir = folder / "library"
            admin_dir = lib_dir / "admin" / "default"
            admin_dir.mkdir(parents=True)
            with zipfile.ZipFile(admin_dir / "sample.cbz", "w") as zf:
                zf.writestr("1.jpg", _make_jpeg("red"))
                zf.writestr("2.jpg", _make_jpeg("blue"))
            # Large noisy PNG (>500 KB) to verify adaptive WebP optimization on ?opt=1
            import os
            big_im = Image.frombytes("RGB", (900, 900), os.urandom(900 * 900 * 3))
            big_buf = io.BytesIO()
            big_im.save(big_buf, "PNG")
            big_png = big_buf.getvalue()
            self.assertGreater(len(big_png), 500_000)
            with zipfile.ZipFile(admin_dir / "big.cbz", "w") as zf:
                zf.writestr("1.png", big_png)

            cfg = Config(
                host="127.0.0.1",
                port=8443,
                allowed_client_nets=(ipaddress.ip_network("127.0.0.0/8"),),
                allowed_nas_nets=(ipaddress.ip_network("127.0.0.0/8"),),
                allowed_hosts=(),
                local_roots=(lib_dir,),
                state_dir=folder,
                tls_enabled=False,
                cookie_secure=False,
            )
            app = create_app(cfg)
            app[ACCOUNTS_KEY].create_user("admin", "pw-normal", admin=True, editor=True)
            server = TestServer(app)
            client = TestClient(server)
            await client.start_server()
            try:
                # Static ETag -> 304
                r1 = await client.get("/style.css")
                self.assertEqual(r1.status, 200)
                etag = r1.headers.get("ETag", "")
                self.assertTrue(etag)
                r2 = await client.get("/style.css", headers={"If-None-Match": etag})
                self.assertEqual(r2.status, 304)

                # Sign in normally
                origin = f"http://{server.host}:{server.port}"
                hdrs = {"Origin": origin, "X-Moyu": "1"}
                sr = await client.post(
                    "/signin",
                    headers=hdrs,
                    json={"name": "admin", "pw": "pw-normal"},
                )
                self.assertEqual(sr.status, 200)
                hdrs["Cookie"] = "moyu2=" + sr.cookies["moyu2"].value

                await client.post(
                    "/connect", headers=hdrs, json={"library_id": "env:admin-home"}
                )
                books = await (await client.get("/books?start=0", headers=hdrs)).json()
                while books["busy"]:
                    await asyncio.sleep(0.05)
                    books = await (await client.get("/books?start=0", headers=hdrs)).json()
                by_name = {item[1]: item[0] for item in books["items"]}
                bkey = by_name["sample.cbz"]
                big_key = by_name["big.cbz"]

                # Normal mode image caching + 304 (max-age=86400)
                im1 = await client.get(f"/image/{bkey}/1", headers=hdrs)
                self.assertEqual(im1.status, 200)
                self.assertEqual(im1.headers.get("Cache-Control"), "private, max-age=86400")
                im_etag = im1.headers.get("ETag", "")
                self.assertTrue(im_etag)
                im2 = await client.get(
                    f"/image/{bkey}/1", headers={**hdrs, "If-None-Match": im_etag}
                )
                self.assertEqual(im2.status, 304)

                # Adaptive WebP optimization on ?opt=1; original/download stay lossless PNG
                im_opt = await client.get(f"/image/{big_key}/1?opt=1", headers=hdrs)
                self.assertEqual(im_opt.status, 200)
                opt_bytes = await im_opt.read()
                self.assertEqual(im_opt.headers.get("Content-Type"), "image/webp")
                self.assertLess(len(opt_bytes), len(big_png))
                im_orig = await client.get(f"/image/{big_key}/1", headers=hdrs)
                self.assertEqual(im_orig.headers.get("Content-Type"), "image/png")
                self.assertEqual(await im_orig.read(), big_png)
                im_dl = await client.get(f"/image/{big_key}/1?download=1", headers=hdrs)
                self.assertEqual(im_dl.headers.get("Content-Type"), "image/png")
                self.assertEqual(await im_dl.read(), big_png)

                # Cover thumbnail (/thumb/{key}/0) writes persistent disk cache in normal mode
                cov_norm = await client.get(f"/thumb/{bkey}/0", headers=hdrs)
                self.assertEqual(cov_norm.status, 200)
                self.assertEqual(cov_norm.headers.get("Cache-Control"), "private, max-age=86400")
                disk_dir = folder / "thumb_cache"
                self.assertTrue(any(disk_dir.glob(f"{bkey}.*")))

                # Single-flight thumbnail deduplication: 4 concurrent requests render only once
                calls = 0
                orig_resize = shelves_mod._resize_image

                def counting_resize(lib, book, pg):
                    nonlocal calls
                    calls += 1
                    return orig_resize(lib, book, pg)

                with mock.patch.object(shelves_mod, "_resize_image", side_effect=counting_resize):
                    resps = await asyncio.gather(
                        *(client.get(f"/thumb/{bkey}/1", headers=hdrs) for _ in range(4))
                    )
                self.assertTrue(all(r.status == 200 for r in resps))
                self.assertEqual(calls, 1)
                self.assertEqual(resps[0].headers.get("Cache-Control"), "private, max-age=86400")

                # Single-flight page image deduplication: 4 concurrent requests read only once
                img_calls = 0
                from moyu.library import Library as LibCls
                orig_read_page = LibCls.read_page_bytes

                def counting_read_page(self_lib, book_entry, pg_idx):
                    nonlocal img_calls
                    img_calls += 1
                    return orig_read_page(self_lib, book_entry, pg_idx)

                with mock.patch.object(
                    LibCls, "read_page_bytes", side_effect=counting_read_page, autospec=True
                ):
                    img_resps = await asyncio.gather(
                        *(client.get(f"/image/{bkey}/2", headers=hdrs) for _ in range(4))
                    )
                self.assertTrue(all(r.status == 200 for r in img_resps))
                self.assertEqual(img_calls, 1)

                # Independent space login MUST return Cache-Control: no-store and NEVER write disk cache
                await client.post(
                    "/private-password",
                    headers=hdrs,
                    json={"action": "set", "normal_pw": "pw-normal", "pw": "pw-indep"},
                )
                await client.post("/exit", headers=hdrs, json={})
                srp = await client.post(
                    "/signin",
                    headers=hdrs,
                    json={"name": "admin", "pw": "pw-indep"},
                )
                hdrs_p = {"Origin": origin, "X-Moyu": "1", "Cookie": "moyu2=" + srp.cookies["moyu2"].value}
                await client.post(
                    "/connect", headers=hdrs_p, json={"library_id": "env:admin-home"}
                )
                books_p = await (await client.get("/books?start=0", headers=hdrs_p)).json()
                while books_p["busy"]:
                    await asyncio.sleep(0.05)
                    books_p = await (await client.get("/books?start=0", headers=hdrs_p)).json()
                imp = await client.get(f"/image/{bkey}/1", headers=hdrs_p)
                self.assertEqual(imp.status, 200)
                self.assertEqual(imp.headers.get("Cache-Control"), "no-store")
                thp = await client.get(f"/thumb/{bkey}/1", headers=hdrs_p)
                self.assertEqual(thp.status, 200)
                self.assertEqual(thp.headers.get("Cache-Control"), "no-store")
                cov_priv = await client.get(f"/thumb/{big_key}/0", headers=hdrs_p)
                self.assertEqual(cov_priv.status, 200)
                self.assertEqual(cov_priv.headers.get("Cache-Control"), "no-store")
                self.assertFalse(any(disk_dir.glob(f"{big_key}.*")))
            finally:
                await client.close()

    async def test_concurrent_composite_scan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            s1 = root / "s1"
            s2 = root / "s2"
            s1.mkdir()
            s2.mkdir()
            (s1 / "a.txt").write_text("one", encoding="utf-8")
            (s2 / "b.txt").write_text("two", encoding="utf-8")
            l1 = Library(LocalBackend(s1))
            l2 = Library(LocalBackend(s2))
            comp = CompositeLibrary([("S1", False, l1), ("S2", False, l2)])
            try:
                await comp.scan()
                self.assertEqual(sorted(x[1] for x in comp.items), ["a.txt", "b.txt"])
                self.assertEqual(comp.source_errors, [])
            finally:
                comp.disconnect()

    def test_webdav_single_flight_archive_download(self) -> None:
        import concurrent.futures
        import threading
        import time as _time
        from moyu.storage import WebDAVBackend

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("1.jpg", _make_jpeg("green"))
        zip_bytes = buf.getvalue()

        backend = WebDAVBackend("http://127.0.0.1:18080/dav/", "", "")
        read_calls = 0
        lock = threading.Lock()

        def fake_read(_path: str, _max_bytes: int) -> bytes:
            nonlocal read_calls
            _time.sleep(0.05)
            with lock:
                read_calls += 1
            return zip_bytes

        def worker() -> list[str]:
            with backend.open_archive_handle("http://127.0.0.1:18080/dav/a.cbz", 10_000_000) as h:
                return h.list_files()

        try:
            with mock.patch.object(backend, "read_bytes", side_effect=fake_read):
                with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
                    results = list(ex.map(lambda _: worker(), range(4)))
            self.assertEqual(read_calls, 1)
            self.assertEqual(results, [["1.jpg"]] * 4)
        finally:
            backend.close()

    def test_extracted_archive_cache_single_flight_and_safety(self) -> None:
        import concurrent.futures
        import threading
        import time as _time
        from moyu.archives import ExtractedArchiveCache

        with tempfile.TemporaryDirectory() as tmp:
            arc_file = Path(tmp) / "solid.cb7"
            arc_file.write_bytes(b"fake-7z")
            cache = ExtractedArchiveCache(max_entries=2)
            extract_calls = 0
            lock = threading.Lock()

            def fake_run(cmd, **_kwargs):
                nonlocal extract_calls
                with lock:
                    extract_calls += 1
                _time.sleep(0.05)
                out_arg = next(a for a in cmd if a.startswith("-o"))
                dest = Path(out_arg[2:])
                (dest / "001.jpg").write_bytes(b"page1")
                (dest / "002.jpg").write_bytes(b"page2")
                return mock.Mock(returncode=0)

            try:
                with (
                    mock.patch("moyu.archives.find_archive_tool", return_value=("7z", "/usr/bin/7z")),
                    mock.patch("moyu.archives.subprocess.run", side_effect=fake_run),
                ):
                    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
                        pages = list(
                            ex.map(
                                lambda p: cache.read_member(arc_file, p, 1_000_000, 10_000_000),
                                ["001.jpg", "002.jpg", "001.jpg", "002.jpg"],
                            )
                        )
                    self.assertEqual(extract_calls, 1)
                    self.assertEqual(pages, [b"page1", b"page2", b"page1", b"page2"])

                    with self.assertRaises(ValueError):
                        cache.read_member(arc_file, "../escape.jpg", 1_000_000, 10_000_000)
            finally:
                cache.clear()

    async def test_library_index_hydration_and_incremental_archive_cache(self) -> None:
        from moyu.db import Database

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            lib_dir = root / "books"
            lib_dir.mkdir()
            with zipfile.ZipFile(lib_dir / "vol1.cbz", "w") as zf:
                zf.writestr("1.jpg", _make_jpeg("yellow"))
                zf.writestr("2.jpg", _make_jpeg("cyan"))

            db = Database(state_dir)
            try:
                # 1. Initial scan persists library_index + archive_meta_cache
                lib1 = Library(LocalBackend(lib_dir), db=db, persist_index=True)
                try:
                    first = await asyncio.to_thread(lib1.folder, lib1.path)
                    await lib1.scan(first)
                    self.assertEqual(len(lib1.items), 1)
                    self.assertEqual(lib1.items[0][1], "vol1.cbz")
                finally:
                    lib1.disconnect()

                # 2. New Library instance hydrates instantly from SQLite index
                lib2 = Library(LocalBackend(lib_dir), db=db, persist_index=True)
                try:
                    hydrated, is_fresh = lib2.hydrate_from_index(max_age_sec=300.0)
                    self.assertTrue(hydrated)
                    self.assertTrue(is_fresh)
                    self.assertFalse(lib2.busy)
                    self.assertEqual(len(lib2.items), 1)

                    # 3. Incremental scan skips re-opening unchanged CBZ
                    with mock.patch.object(
                        lib2.backend, "open_archive_handle", wraps=lib2.backend.open_archive_handle
                    ) as mock_open:
                        first2 = await asyncio.to_thread(lib2.folder, lib2.path)
                        await lib2.scan(first2)
                        self.assertEqual(mock_open.call_count, 0)
                        self.assertEqual(len(lib2.items), 1)
                finally:
                    lib2.disconnect()

                # 4. Private library (persist_index=False) NEVER writes to SQLite index/cache
                priv_dir = root / "priv"
                priv_dir.mkdir()
                with zipfile.ZipFile(priv_dir / "secret.cbz", "w") as zf:
                    zf.writestr("1.jpg", _make_jpeg("black"))
                lib_priv = Library(LocalBackend(priv_dir), db=db, persist_index=False)
                try:
                    first_p = await asyncio.to_thread(lib_priv.folder, lib_priv.path)
                    await lib_priv.scan(first_p)
                    self.assertIsNone(db.get_library_index(lib_priv.path))
                    row_cnt = db.execute(
                        "SELECT COUNT(*) FROM archive_meta_cache WHERE path LIKE '%secret.cbz%'"
                    ).fetchone()[0]
                    self.assertEqual(row_cnt, 0)
                finally:
                    lib_priv.disconnect()
            finally:
                db.close()

    async def test_refactor_byte_cap_pdf_fast_streaming_and_http_pool(self) -> None:
        import pymupdf
        import threading
        from moyu import storage as storage_mod
        from moyu.documents import render_pdf_page_fast
        from moyu.translate import TranslationService
        from moyu.db import Database

        # 1. Remote archive cache byte cap evicts older ZIP and skips oversized ZIP
        buf1 = io.BytesIO()
        with zipfile.ZipFile(buf1, "w") as zf:
            zf.writestr("1.txt", b"a" * 500)
        z_small = buf1.getvalue()
        buf2 = io.BytesIO()
        with zipfile.ZipFile(buf2, "w") as zf:
            zf.writestr("1.txt", b"b" * 1200)
        z_big = buf2.getvalue()

        backend = storage_mod.WebDAVBackend("http://127.0.0.1:18080/dav/", "", "")
        try:
            with (
                mock.patch.object(storage_mod, "_ARCHIVE_CACHE_MAX_BYTES", len(z_small) + 100),
                mock.patch.object(backend, "read_bytes", side_effect=[z_small, z_big]),
            ):
                with backend.open_archive_handle("http://127.0.0.1:18080/dav/s.cbz", 10_000_000) as h:
                    self.assertEqual(h.list_files(), ["1.txt"])
                self.assertEqual(len(backend._archive_cache), 1)
                with backend.open_archive_handle("http://127.0.0.1:18080/dav/b.cbz", 10_000_000) as h:
                    self.assertEqual(h.list_files(), ["1.txt"])
                # Oversized archive is not cached
                self.assertNotIn("http://127.0.0.1:18080/dav/b.cbz", backend._archive_cache)
        finally:
            backend.close()

        # 2. render_pdf_page_fast returns valid WebP (or PNG) directly
        doc = pymupdf.open()
        pg = doc.new_page(width=400, height=600)
        pg.insert_text((50, 100), "Moyu Fast PDF")
        pdf_bytes = doc.tobytes()
        doc.close()
        out_bytes, out_mime = render_pdf_page_fast(pdf_bytes, 0, threading.Lock())
        self.assertIn(out_mime, ("image/webp", "image/png"))
        self.assertGreater(len(out_bytes), 50)

        # 3. Reusable HTTP session lifecycle on TranslationService
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp))
            try:
                svc = TranslationService(db, Config())
                s1 = await svc._get_http_session()
                s2 = await svc._get_http_session()
                self.assertIs(s1, s2)
                await svc.close()
                self.assertTrue(s1.closed)
                await svc.close()  # idempotent
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
