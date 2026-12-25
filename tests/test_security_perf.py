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
                bkey = books["items"][0][0]

                # Normal mode image caching + 304
                im1 = await client.get(f"/image/{bkey}/1", headers=hdrs)
                self.assertEqual(im1.status, 200)
                self.assertEqual(im1.headers.get("Cache-Control"), "private, max-age=300")
                im_etag = im1.headers.get("ETag", "")
                self.assertTrue(im_etag)
                im2 = await client.get(
                    f"/image/{bkey}/1", headers={**hdrs, "If-None-Match": im_etag}
                )
                self.assertEqual(im2.status, 304)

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
                self.assertEqual(resps[0].headers.get("Cache-Control"), "private, max-age=300")

                # Independent space login MUST return Cache-Control: no-store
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
                imp = await client.get(f"/image/{bkey}/1", headers=hdrs_p)
                self.assertEqual(imp.status, 200)
                self.assertEqual(imp.headers.get("Cache-Control"), "no-store")
                thp = await client.get(f"/thumb/{bkey}/1", headers=hdrs_p)
                self.assertEqual(thp.status, 200)
                self.assertEqual(thp.headers.get("Cache-Control"), "no-store")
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


if __name__ == "__main__":
    unittest.main()
