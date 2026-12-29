"""End-to-end API tests covering SMB mock, Local dir + CBZ, progress sync, metadata, admin, and translation."""

from __future__ import annotations

import asyncio
import io
import ipaddress
import ntpath
import os
import tempfile
import types
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import pymupdf
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from moyu import storage
from moyu.config import Config
from moyu.entrypoint import ensure_admin, ensure_tls_cert
from moyu.server import ACCOUNTS_KEY, CONFIG_KEY, TRANSLATOR_KEY, create_app


def _build_mock_smbclient(root: Path) -> types.SimpleNamespace:
    def local(smb_path: str) -> Path:
        return root / ntpath.basename(smb_path)

    return types.SimpleNamespace(
        ClientConfig=lambda **kw: None,
        reset_connection_cache=lambda *a, **kw: None,
        scandir=lambda path, **kw: os.scandir(root),
        open_file=lambda path, mode="rb", **kw: local(path).open(mode),
        replace=lambda src, dst, **kw: local(src).replace(local(dst)),
        remove=lambda path, **kw: local(path).unlink(),
    )


def _sample_jpeg_bytes(color: str = "red") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (200, 300), color).save(buf, "JPEG")
    return buf.getvalue()


class TestMoyuAPI(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.folder = Path(self.tmpdir.name)
        self.root = self.folder / "share"
        self.root.mkdir()
        self.local_root = self.folder / "library"
        self.local_root.mkdir()

        # Local library contains a CBZ comic archive
        cbz_path = self.local_root / "[社团] テスト作品 [日本語].cbz"
        with zipfile.ZipFile(cbz_path, "w") as zf:
            zf.writestr("1.jpg", _sample_jpeg_bytes("blue"))
            zf.writestr("2.jpg", _sample_jpeg_bytes("green"))

        (self.root / "a.txt").write_bytes(b"hello")
        for name in (".thumb", "2.webp", "1.webp", "10.webp"):
            (self.root / name).write_bytes(b"RIFF1234WEBP" + name.encode())
        Image.new("RGB", (600, 900), "red").save(self.root / "1.webp")

        mock_smb = _build_mock_smbclient(self.root)
        self.smb_patches = [mock.patch.object(storage, "smbclient", mock_smb)]
        for patcher in self.smb_patches:
            patcher.start()

        self.config = Config(
            host="0.0.0.0",
            port=8443,
            allowed_client_nets=(ipaddress.ip_network("127.0.0.0/8"),),
            allowed_nas_nets=(ipaddress.ip_network("127.0.0.0/8"),),
            allowed_hosts=("192.168.1.170:8443",),
            local_roots=(self.local_root,),
            state_dir=self.folder,
            tls_enabled=True,
            cert_file=self.folder / "certs" / "cert.pem",
            key_file=self.folder / "certs" / "key.pem",
            cookie_secure=True,
        )
        self.app = create_app(self.config)
        self.app[ACCOUNTS_KEY].create_user("admin", "test-password", admin=True, editor=True)

        self.server = TestServer(self.app)
        self.client = TestClient(self.server)
        await self.client.start_server()
        self.headers = {
            "Origin": "https://192.168.1.170:8443",
            "Host": "192.168.1.170:8443",
            "X-Moyu": "1",
        }

    async def asyncTearDown(self) -> None:
        await self.client.close()
        for patcher in self.smb_patches:
            patcher.stop()
        self.tmpdir.cleanup()

    async def _api(self, path: str, data=None, status: int = 200):
        if data is not None:
            resp = await self.client.post(path, headers=self.headers, json=data)
        else:
            resp = await self.client.get(path, headers=self.headers)
        text = await resp.text()
        self.assertEqual(resp.status, status, f"{path}: {resp.status} {text}")
        if path == "/signin" and status == 200:
            self.headers["Cookie"] = "moyu2=" + resp.cookies["moyu2"].value
        return await resp.json()

    async def test_health_endpoint(self) -> None:
        resp = await self.client.get("/health")
        self.assertEqual(resp.status, 200)
        self.assertEqual(await resp.json(), {"status": "ok"})

    async def test_full_user_and_library_workflow(self) -> None:
        login = {
            "path": r"\\127.0.0.1\share",
            "user": "mock",
            "pw": "test-nas-secret",
            "save": True,
        }
        await self._api("/connect", login, 401)

        bad = await self.client.post(
            "/signin",
            headers={**self.headers, "Content-Type": "application/json"},
            data="{not-json",
        )
        self.assertEqual(bad.status, 400)

        signin_res = await self._api("/signin", {"name": "admin", "pw": "test-password"})
        self.assertEqual(signin_res["local_roots"], [str(self.local_root)])
        await self._api(
            "/admin",
            {"action": "create", "name": "reader", "pw": "test-reader", "editor": False},
        )
        result = await self._api("/connect", login)
        self.assertNotIn("test-nas-secret", str(result))

        await self._api("/logout", {})
        await self._api("/connect", {**login, "pw": ""})
        await asyncio.sleep(0.1)

        items = (await self._api("/books"))["items"]
        txt_key = items[0][0]
        doc_url = "/doc/" + txt_key
        book_item = items[1]
        self.assertEqual(book_item[2], 3)

        img_resp = await self.client.get(f"/image/{book_item[0]}/3", headers=self.headers)
        self.assertTrue((await img_resp.read()).endswith(b"10.webp"))

        thumb_resp = await self.client.get(f"/thumb/{book_item[0]}/1", headers=self.headers)
        self.assertEqual(thumb_resp.status, 200)
        thumb_bytes = await thumb_resp.read()
        self.assertTrue(
            thumb_bytes.startswith(b"\xff\xd8")
            or (thumb_bytes.startswith(b"RIFF") and thumb_bytes[8:12] == b"WEBP")
        )

        pdf_doc = pymupdf.open()
        pdf_doc.new_page()
        pdf_doc.save(self.root / "demo.pdf")
        pdf_doc.close()

        await self._api("/refresh", {})
        await asyncio.sleep(0.1)
        pdf_key = next(
            b[0] for b in (await self._api("/books"))["items"] if b[1] == "demo.pdf"
        )
        self.assertEqual((await self._api(f"/doc/{pdf_key}"))["pages"], 1)
        await self._api(f"/doc/{pdf_key}", {}, 403)

        # Shelves, custom title/lang metadata, tags, rename, progress sync
        bk = book_item[0]
        await self._api("/shelves", {"action": "create", "name": "A"})
        await self._api(
            "/shelves",
            {
                "action": "save",
                "name": "A",
                "key": bk,
                "title": "自定义书名",
                "lang": "中文",
                "tags": ["春日", "随笔"],
                "author": "作者",
                "intro": "简介",
            },
        )
        await self._api("/shelves", {"action": "rename", "old": "A", "name": "B"})
        await self._api("/progress", {"key": bk, "page": 2, "time": 1700000000000})
        books_res = await self._api("/books")
        self.assertEqual(books_res["meta"][bk]["shelf"], "B")
        self.assertEqual(books_res["meta"][bk]["title"], "自定义书名")
        self.assertEqual(books_res["meta"][bk]["lang"], "中文")
        self.assertEqual(books_res["progress"][bk]["page"], 2)

        # Edit TXT with backup and conflict check
        doc_meta = await self._api(doc_url)
        doc_meta["text"] = "修改"
        await self._api(doc_url, doc_meta)
        self.assertEqual((self.root / "a.txt").read_text(encoding="utf-8"), "修改")
        self.assertEqual(next(self.root.glob("*.bak")).read_bytes(), b"hello")
        await self._api(doc_url, doc_meta, 409)

        # Password change re-encrypts saved NAS password
        await self._api("/password", {"old": "test-password", "pw": "changed-password"})
        await self._api("/exit", {})
        await self._api("/me", None, 401)

        # Reader role isolation
        reader_info = await self._api("/signin", {"name": "reader", "pw": "test-reader"})
        self.assertFalse(reader_info["history"])
        await self._api("/admin", {}, 403)
        await self._api("/connect", login)
        await asyncio.sleep(0.1)
        await self._api(doc_url, doc_meta, 403)
        reader_books = await self._api("/books")
        self.assertFalse(reader_books["meta"])
        self.assertFalse(reader_books["shelves"])
        self.assertFalse(reader_books["progress"])

        # Admin password still decrypts saved NAS password and preserves catalog
        await self._api("/exit", {})
        await self._api("/signin", {"name": "admin", "pw": "changed-password"})
        await self._api("/connect", {**login, "pw": ""})
        await asyncio.sleep(0.1)
        self.assertEqual((await self._api("/books"))["meta"][bk]["tags"], ["春日", "随笔"])

        await self._api("/shelves", {"action": "remove", "old": "B"})
        self.assertEqual((await self._api("/books"))["meta"][bk]["shelf"], "")

        # Admin can toggle admin role and delete user
        await self._api("/admin", {"action": "admin", "name": "reader"})
        users_after = (await self._api("/admin", {}))["users"]
        reader_row = next(u for u in users_after if u["name"] == "reader")
        self.assertEqual(reader_row["admin"], 1)
        await self._api("/admin", {"action": "delete", "name": "reader"})
        users_final = (await self._api("/admin", {}))["users"]
        self.assertFalse(any(u["name"] == "reader" for u in users_final))

    async def test_local_cbz_and_translation_endpoints(self) -> None:
        await self._api("/signin", {"name": "admin", "pw": "test-password"})
        await self._api(
            "/connect", {"protocol": "local", "path": str(self.local_root)}
        )
        await asyncio.sleep(0.1)
        res = await self._api("/books")
        self.assertEqual(res["protocol"], "local")
        self.assertEqual(len(res["items"]), 1)
        book_key = res["items"][0][0]
        self.assertEqual(res["parsed"][book_key]["lang"], "日本語")
        self.assertEqual(res["parsed"][book_key]["title"], "テスト作品")

        # Configure two-layer translation (built-in ONNX + colloquial text LLM)
        cfg = await self._api(
            "/translate/config",
            {
                "ocr_engine": "onnx",
                "mt_provider": "llm",
                "api_base": "https://api.example.com/v1",
                "api_key": "sk-test",
                "model": "gpt-4o-mini",
                "target_lang": "简体中文",
            },
        )
        self.assertTrue(cfg["enabled"])
        self.assertTrue(cfg["has_key"])
        self.assertEqual(cfg["ocr_engine"], "onnx")
        self.assertEqual(cfg["mt_provider"], "llm")

        fake_ocr_blocks = [
            {"x": 5.0, "y": 5.0, "w": 30.0, "h": 15.0, "orig": "テスト", "trans": ""}
        ]
        with (
            mock.patch.object(
                self.app[TRANSLATOR_KEY].onnx_ocr, "run_ocr", return_value=fake_ocr_blocks
            ),
            mock.patch.object(
                self.app[TRANSLATOR_KEY], "_translate_texts_mt", return_value=["测试"]
            ),
        ):
            tr = await self._api(f"/translate/{book_key}/1", {"force": False})
            self.assertEqual(tr["blocks"][0]["trans"], "测试")
            self.assertFalse(tr["cached"])
            tr2 = await self._api(f"/translate/{book_key}/1", {"force": False})
            self.assertTrue(tr2["cached"])

        # ONNX model & font endpoints (admin only)
        ms = await self._api("/translate/models?mode=auto")
        self.assertIn("groups", ms)
        self.assertIn("detector", ms["groups"])
        self.assertIn("charspot_nano", ms["groups"])
        self.assertIn("charspot_small", ms["groups"])
        self.assertIn("lama", ms["groups"])
        fonts_res = await self._api("/translate/fonts")
        self.assertIn("fonts", fonts_res)

        # /books returns variants dict
        books_res = await self._api("/books")
        self.assertIn("variants", books_res)

    async def test_favorites_bookmarks_batch_backups_and_pwa(self) -> None:
        # PWA static assets are publicly accessible
        for asset in ("/manifest.json", "/icon.svg", "/sw.js"):
            resp = await self.client.get(asset, headers=self.headers)
            self.assertEqual(resp.status, 200, asset)

        # Put an editable txt file in local library
        (self.local_root / "memo.txt").write_text("v1", encoding="utf-8")

        await self._api("/signin", {"name": "admin", "pw": "test-password"})
        await self._api("/connect", {"protocol": "local", "path": str(self.local_root)})
        await asyncio.sleep(0.1)

        items = (await self._api("/books"))["items"]
        book_key = next(b[0] for b in items if b[2] > 0)
        txt_key = next(b[0] for b in items if b[1] == "memo.txt")

        # Favorite toggle
        fav_res = await self._api("/shelves", {"action": "favorite", "key": book_key})
        self.assertTrue(fav_res["meta"][book_key]["favorite"])

        # Batch auto_meta and add_tags
        await self._api(
            "/shelves",
            {"action": "batch", "op": "auto_meta", "keys": [book_key]},
        )
        batch_tags = await self._api(
            "/shelves",
            {"action": "batch", "op": "add_tags", "keys": [book_key], "tags": ["精选"]},
        )
        self.assertEqual(batch_tags["meta"][book_key]["title"], "テスト作品")
        self.assertIn("精选", batch_tags["meta"][book_key]["tags"])

        # Bookmarks CRUD
        bm = await self._api(
            f"/bookmarks/{book_key}",
            {"action": "add", "page": 1, "note": "开篇"},
        )
        self.assertEqual(len(bm["bookmarks"]), 1)
        self.assertEqual(bm["bookmarks"][0]["note"], "开篇")
        bm_get = await self._api(f"/bookmarks/{book_key}")
        self.assertEqual(len(bm_get["bookmarks"]), 1)
        bm_del = await self._api(
            f"/bookmarks/{book_key}", {"action": "remove", "page": 1}
        )
        self.assertEqual(bm_del["bookmarks"], [])

        # .bak backup list, restore, and delete
        meta = await self._api(f"/doc/{txt_key}")
        meta["text"] = "v2"
        save_res = await self._api(f"/doc/{txt_key}", meta)
        bak_name = save_res["backup"]
        self.assertEqual((self.local_root / "memo.txt").read_text(encoding="utf-8"), "v2")

        baks = (await self._api(f"/doc/{txt_key}/backups"))["backups"]
        self.assertEqual(baks[0]["name"], bak_name)

        restore_res = await self._api(
            f"/doc/{txt_key}/backups", {"action": "restore", "name": bak_name}
        )
        self.assertEqual((self.local_root / "memo.txt").read_text(encoding="utf-8"), "v1")
        self.assertTrue(restore_res["backup"].endswith(".bak"))

        del_res = await self._api(
            f"/doc/{txt_key}/backups", {"action": "delete", "name": bak_name}
        )
        self.assertFalse(any(b["name"] == bak_name for b in del_res["backups"]))

    async def test_comicinfo_upload_download_export_sessions_audit_and_bubble_edit(self) -> None:
        from aiohttp import FormData

        # ComicInfo.xml inside a local CBZ archive
        cbz_ci = self.local_root / "ci_book.cbz"
        with zipfile.ZipFile(cbz_ci, "w") as zf:
            zf.writestr("1.jpg", _sample_jpeg_bytes("red"))
            zf.writestr(
                "ComicInfo.xml",
                b"<ComicInfo><Title>CI Title</Title><Writer>CI Author</Writer>"
                b"<Summary>CI Intro</Summary><LanguageISO>ja</LanguageISO><Tags>tag1,tag2</Tags></ComicInfo>",
            )
        # Markdown document
        (self.local_root / "notes.md").write_bytes(b"# Hello\nWorld")

        await self._api("/signin", {"name": "admin", "pw": "test-password"})
        await self._api("/connect", {"protocol": "local", "path": str(self.local_root)})
        await asyncio.sleep(0.15)

        res = await self._api("/books")
        ci_key = next(b[0] for b in res["items"] if b[1] == "ci_book.cbz")
        md_key = next(b[0] for b in res["items"] if b[1] == "notes.md")
        self.assertEqual(res["parsed"][ci_key]["title"], "CI Title")
        self.assertEqual(res["parsed"][ci_key]["author"], "CI Author")
        self.assertEqual(res["parsed"][ci_key]["lang"], "日本語")
        self.assertEqual(res["parsed"][ci_key]["intro"], "CI Intro")
        self.assertEqual(res["parsed"][ci_key]["tags"], ["tag1", "tag2"])

        # Manual translation bubble save endpoint
        saved_tr = await self._api(
            f"/translate/{ci_key}/1/save",
            {"blocks": [{"x": 10, "y": 20, "w": 30, "h": 12, "orig": "原文", "trans": "手动译文"}]},
        )
        self.assertEqual(saved_tr["blocks"][0]["trans"], "手动译文")

        # Markdown read/edit
        md_meta = await self._api(f"/doc/{md_key}")
        self.assertEqual(md_meta["kind"], "md")
        md_meta["text"] = "# Updated\nBody"
        await self._api(f"/doc/{md_key}", md_meta)
        self.assertEqual((self.local_root / "notes.md").read_text(encoding="utf-8"), "# Updated\nBody")

        # Download original doc
        dl = await self.client.get(f"/download/doc/{md_key}", headers=self.headers)
        self.assertEqual(dl.status, 200)
        self.assertEqual(await dl.read(), b"# Updated\nBody")
        self.assertIn("attachment", dl.headers.get("Content-Disposition", ""))

        # Upload new file & duplicate 409
        form = FormData()
        form.add_field("file", b"uploaded-text", filename="up.txt", content_type="text/plain")
        up = await self.client.post("/upload", headers=self.headers, data=form)
        self.assertEqual(up.status, 200)
        self.assertEqual((self.local_root / "up.txt").read_bytes(), b"uploaded-text")

        form2 = FormData()
        form2.add_field("file", b"dup", filename="up.txt", content_type="text/plain")
        dup = await self.client.post("/upload", headers=self.headers, data=form2)
        self.assertEqual(dup.status, 409)

        # Export & import personal data
        await self._api("/shelves", {"action": "create", "name": "ExpShelf"})
        await self._api("/progress", {"key": ci_key, "page": 1, "time": 1700000000000})
        exported = await self._api("/profile/export")
        self.assertIn("ExpShelf", exported["shelves"])
        imp = await self._api("/profile/import", exported)
        self.assertTrue(imp["ok"])

        # Sessions & audit log
        sess = await self._api("/sessions")
        self.assertTrue(any(s["current"] for s in sess["sessions"]))
        audit = await self._api("/audit?limit=20")
        self.assertTrue(any(log["event"] == "signin_ok" for log in audit["logs"]))
        self.assertTrue(any(log["event"] == "file_uploaded" for log in audit["logs"]))

    async def test_local_browse_mkdir_and_per_user_root_isolation(self) -> None:
        alice_dir = self.local_root / "alice"
        bob_dir = self.local_root / "bob"
        alice_dir.mkdir()
        bob_dir.mkdir()

        await self._api("/signin", {"name": "admin", "pw": "test-password"})
        # Browse root & create subdir via API
        listing = await self._api(f"/local/browse?path={self.local_root}")
        self.assertEqual({d["name"] for d in listing["dirs"]}, {"alice", "bob"})
        created = await self._api(
            "/local/mkdir", {"parent": str(self.local_root), "name": "shared"}
        )
        self.assertTrue(Path(created["path"]).is_dir())
        # Reject invalid folder name
        await self._api(
            "/local/mkdir", {"parent": str(self.local_root), "name": "../escape"}, 400
        )

        # Create read-only user restricted to alice_dir
        await self._api(
            "/admin",
            {
                "action": "create",
                "name": "alice",
                "pw": "alice-password-1",
                "editor": False,
                "local_roots": f"Alice={alice_dir}",
            },
        )
        await self._api("/exit", {})
        alice_info = await self._api("/signin", {"name": "alice", "pw": "alice-password-1"})
        self.assertEqual(alice_info["local_roots"], [str(alice_dir)])
        self.assertEqual(alice_info["local_root_items"][0]["label"], "Alice")

        # Alice can connect to her own folder, cannot connect to bob_dir or root, cannot mkdir
        await self._api("/connect", {"protocol": "local", "path": str(bob_dir)}, 400)
        await self._api("/connect", {"protocol": "local", "path": str(self.local_root)}, 400)
        await self._api("/local/mkdir", {"parent": str(alice_dir), "name": "nope"}, 403)
        await self._api("/connect", {"protocol": "local", "path": str(alice_dir)})
        await self._api("/exit", {})

        # Admin restricts alice to bob_dir via action=roots
        await self._api("/signin", {"name": "admin", "pw": "test-password"})
        await self._api(
            "/admin",
            {"action": "roots", "name": "alice", "local_roots": str(bob_dir)},
        )
        # Even if admin accidentally specifies a path outside global roots, ceiling blocks it
        await self._api(
            "/admin",
            {"action": "roots", "name": "alice", "local_roots": str(self.folder / "outside")},
        )
        await self._api("/exit", {})
        alice_info2 = await self._api("/signin", {"name": "alice", "pw": "alice-password-1"})
        self.assertEqual(alice_info2["local_roots"], [])

        # Newly created normal user with empty local_roots gets NO access under default "none"
        await self._api("/exit", {})
        await self._api("/signin", {"name": "admin", "pw": "test-password"})
        await self._api(
            "/admin",
            {"action": "create", "name": "guest", "pw": "guest-password-1", "editor": False},
        )
        await self._api("/exit", {})
        guest_info = await self._api("/signin", {"name": "guest", "pw": "guest-password-1"})
        self.assertEqual(guest_info["local_roots"], [])
        await self._api("/connect", {"protocol": "local", "path": str(self.local_root)}, 400)

    async def test_short_non_empty_password_and_empty_rejected(self) -> None:
        too_long = "a" * 257
        await self._api("/signin", {"name": "admin", "pw": "test-password"})
        await self._api(
            "/admin",
            {"action": "create", "name": "shortu", "pw": "", "editor": False},
            400,
        )
        await self._api(
            "/admin",
            {"action": "create", "name": "shortu", "pw": too_long, "editor": False},
            400,
        )
        await self._api(
            "/admin",
            {"action": "create", "name": "shortu", "pw": "123", "editor": False},
        )
        await self._api("/exit", {})
        await self._api("/signin", {"name": "shortu", "pw": ""}, 400)
        await self._api("/signin", {"name": "shortu", "pw": too_long}, 400)
        await self._api("/signin", {"name": "shortu", "pw": "123"})
        await self._api("/password", {"old": "123", "pw": ""}, 400)
        await self._api("/password", {"old": "123", "pw": too_long}, 400)
        await self._api("/password", {"old": "123", "pw": "a"})

    async def test_default_user_local_roots_user_template(self) -> None:
        from moyu.storage import resolve_user_local_roots

        alice_dir = self.local_root / "alice"
        bob_dir = self.local_root / "bob"
        shared_dir = self.local_root / "shared"
        alice_dir.mkdir()
        bob_dir.mkdir()
        shared_dir.mkdir()

        cfg = Config(
            local_roots=(self.local_root,),
            default_user_local_roots=f"我的书库={self.local_root}/{{user}},公共={shared_dir}",
        )
        alice_row = {"name": "alice", "admin": 0, "local_roots": ""}
        roots, labels = resolve_user_local_roots(alice_row, cfg)
        self.assertEqual([r.resolve() for r in roots], [alice_dir.resolve(), shared_dir.resolve()])
        self.assertEqual([lbl for lbl, _ in labels], ["我的书库", "公共"])

        # Admin still gets global root
        admin_row = {"name": "admin", "admin": 1, "local_roots": ""}
        admin_roots, _ = resolve_user_local_roots(admin_row, cfg)
        self.assertEqual(admin_roots, (self.local_root,))

        # Unsafe username rejected cleanly
        bad_row = {"name": "../etc", "admin": 0, "local_roots": ""}
        self.assertEqual(resolve_user_local_roots(bad_row, cfg), ((), ()))

    async def test_entrypoint_cert_admin_and_cli_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            cfg = Config(
                host="127.0.0.1",
                state_dir=state,
                tls_enabled=True,
                cert_file=state / "certs" / "cert.pem",
                key_file=state / "certs" / "key.pem",
                cert_sans=("moyu.local",),
            )
            self.assertTrue(ensure_tls_cert(cfg))
            self.assertTrue(cfg.cert_file.exists())
            self.assertTrue(cfg.key_file.exists())
            self.assertFalse(ensure_tls_cert(cfg))

            generated = ensure_admin(cfg)
            self.assertIsNotNone(generated)
            self.assertIsNone(ensure_admin(cfg))

            # Verify CLI password reset works on admin
            from moyu.accounts import AccountService
            from moyu.db import Database

            db = Database(state)
            try:
                svc = AccountService(db, cfg)
                svc.reset_password_cli("admin", "new-strong-password-123")
                self.assertIsNotNone(svc.get_user("admin"))
            finally:
                db.close()

    async def test_dual_password_private_vault_and_library_switching(self) -> None:
        # 1. Admin default home points to <local_root>/admin/default (not raw <local_root>)
        admin_home = self.local_root / "admin" / "default"
        admin_home.mkdir(parents=True)
        (admin_home / "admin_only.txt").write_bytes(b"admin note")
        admin_info = await self._api("/signin", {"name": "admin", "pw": "test-password"})
        admin_home_entries = [x for x in admin_info["libraries"] if x["id"] == "env:admin-home"]
        self.assertEqual(len(admin_home_entries), 1)
        self.assertEqual(admin_home_entries[0]["name"], "默认书库")
        self.assertEqual(admin_home_entries[0]["path"], str(admin_home))
        self.assertFalse(any(x["path"] == str(self.local_root) for x in admin_info["libraries"]))
        await self._api("/connect", {"library_id": "env:admin-home"})
        admin_books = await self._api("/books?start=0")
        self.assertEqual([b[1] for b in admin_books["items"]], ["admin_only.txt"])

        # Admin creates shared library, pre-registered missing dir, and auto_home user
        shared_dir = self.local_root / "shared_comics"
        res_shared = await self._api(
            "/libraries",
            {
                "name": "公共漫画",
                "protocol": "local",
                "path": str(shared_dir),
                "owner": "",
                "allowed_users": "*",
                "create_dir": True,
            },
        )
        shared_id = res_shared["library"]["id"]
        self.assertTrue(res_shared["library"]["exists"])
        self.assertTrue(shared_dir.is_dir())
        (shared_dir / "pub.txt").write_bytes(b"public note")

        missing_dir = self.local_root / "to_mount_later"
        res_missing = await self._api(
            "/libraries",
            {
                "name": "待挂载盘",
                "protocol": "local",
                "path": str(missing_dir),
                "owner": "",
                "create_dir": False,
            },
        )
        self.assertFalse(res_missing["library"]["exists"])

        # Create alice with auto_home=True
        await self._api(
            "/admin",
            {
                "action": "create",
                "name": "alice",
                "pw": "alice-normal",
                "editor": True,
                "auto_home": True,
            },
        )
        alice_home = self.local_root / "alice" / "default"
        self.assertTrue(alice_home.is_dir())
        (alice_home / "mine.txt").write_bytes(b"alice note")
        priv_dir = alice_home / "vault"
        priv_dir.mkdir(parents=True)
        (priv_dir / "secret.txt").write_bytes(b"vault note")

        # 2. Normal login: one-click switching between 默认书库 and 公共漫画
        await self._api("/exit", {})
        info_norm = await self._api("/signin", {"name": "alice", "pw": "alice-normal"})
        self.assertFalse(info_norm["private_mode"])
        names = [x["name"] for x in info_norm["libraries"]]
        self.assertIn("默认书库", names)
        self.assertIn("公共漫画", names)
        home_id = next(x["id"] for x in info_norm["libraries"] if x["name"] == "默认书库")

        # Switch to home then shared without logout
        sw_home = await self._api("/connect", {"library_id": home_id})
        self.assertFalse(sw_home["lib_private"])
        self.assertEqual(sw_home["library_id"], home_id)
        sw_pub = await self._api("/connect", {"library_id": shared_id})
        self.assertFalse(sw_pub["lib_private"])
        self.assertEqual(sw_pub["library_id"], shared_id)

        # Normal session cannot create private library
        await self._api(
            "/libraries",
            {
                "name": "私密库",
                "protocol": "local",
                "path": str(priv_dir),
                "is_private": True,
            },
            403,
        )

        # 3. Set private password (reject wrong normal pw, identical pw, >256 chars)
        await self._api(
            "/private-password",
            {"action": "set", "normal_pw": "wrong", "pw": "alice-secret"},
            400,
        )
        await self._api(
            "/private-password",
            {"action": "set", "normal_pw": "alice-normal", "pw": "alice-normal"},
            400,
        )
        await self._api(
            "/private-password",
            {"action": "set", "normal_pw": "alice-normal", "pw": "x" * 257},
            400,
        )
        await self._api(
            "/private-password",
            {"action": "set", "normal_pw": "alice-normal", "pw": "alice-secret"},
        )

        # 4. Private login with private password
        await self._api("/exit", {})
        info_priv = await self._api("/signin", {"name": "alice", "pw": "alice-secret"})
        self.assertTrue(info_priv["private_mode"])

        # Create private local library and private SMB library (encrypted with private key)
        res_priv_lib = await self._api(
            "/libraries",
            {
                "name": "我的私密库",
                "protocol": "local",
                "path": str(priv_dir),
                "is_private": True,
            },
        )
        priv_lib_id = res_priv_lib["library"]["id"]
        self.assertTrue(res_priv_lib["library"]["is_private"])
        await self._api(
            "/libraries",
            {
                "name": "私密SMB",
                "protocol": "smb",
                "path": r"\\127.0.0.1\share",
                "login": "u",
                "pw": "smb-priv-pw",
                "is_private": True,
            },
        )

        # Connect to private library, record private shelf/progress
        sw_priv = await self._api("/connect", {"library_id": priv_lib_id})
        self.assertTrue(sw_priv["lib_private"])
        await self._api("/shelves", {"action": "create", "name": "秘密书架"})
        await self._api("/progress", {"key": "privbook1", "page": 7})

        # Seamlessly switch from private library to normal shared library and back
        sw_back_norm = await self._api("/connect", {"library_id": shared_id})
        self.assertFalse(sw_back_norm["lib_private"])
        books_norm = await self._api("/books?start=0")
        self.assertNotIn("秘密书架", books_norm["shelves"])
        self.assertNotIn("privbook1", books_norm["progress"])

        sw_back_priv = await self._api("/connect", {"library_id": priv_lib_id})
        self.assertTrue(sw_back_priv["lib_private"])
        books_priv = await self._api("/books?start=0")
        self.assertIn("秘密书架", books_priv["shelves"])
        self.assertEqual(books_priv["progress"]["privbook1"]["page"], 7)

        # 5. Export in private mode: default excludes private; include_private=1 includes
        exp_default = await self._api("/profile/export")
        self.assertFalse(exp_default["includes_private"])
        self.assertNotIn("private_shelves", exp_default)
        self.assertNotIn("privbook1", exp_default["progress"])
        self.assertFalse(any(x["is_private"] for x in exp_default["libraries"]))

        exp_all = await self._api("/profile/export?include_private=1")
        self.assertTrue(exp_all["includes_private"])
        self.assertIn("秘密书架", exp_all["private_shelves"])
        self.assertIn("privbook1", exp_all["progress"])
        self.assertTrue(any(x["is_private"] for x in exp_all["libraries"]))

        # 6. Normal login sees zero private traces; import ignores private items
        await self._api("/exit", {})
        info_norm2 = await self._api("/signin", {"name": "alice", "pw": "alice-normal"})
        self.assertFalse(info_norm2["private_mode"])
        self.assertFalse(any(x["is_private"] for x in info_norm2["libraries"]))
        exp_norm_force = await self._api("/profile/export?include_private=1")
        self.assertFalse(exp_norm_force["includes_private"])
        self.assertNotIn("privbook1", exp_norm_force["progress"])

        await self._api(
            "/profile/import",
            {
                "shelves": ["公开导入"],
                "private_shelves": ["不该导入"],
                "progress": {"leak": {"page": 2, "time": 1000, "is_private": True}},
            },
        )
        exp_after = await self._api("/profile/export")
        self.assertIn("公开导入", exp_after["shelves"])
        self.assertNotIn("leak", exp_after["progress"])

        # 7. Admin NEVER sees alice's private libraries; promoted admin gets NO auto env:admin-home
        await self._api("/exit", {})
        await self._api("/signin", {"name": "admin", "pw": "test-password"})
        adm_libs = await self._api("/libraries?scope=admin")
        self.assertFalse(any(x["is_private"] for x in adm_libs["libraries"]))
        self.assertFalse(any(x["name"] == "我的私密库" for x in adm_libs["libraries"]))

        await self._api(
            "/admin",
            {
                "action": "create",
                "name": "bob",
                "pw": "bob-password-1",
                "editor": True,
                "auto_home": False,
            },
        )
        await self._api("/admin", {"action": "admin", "name": "bob"})
        await self._api("/exit", {})
        bob_info = await self._api("/signin", {"name": "bob", "pw": "bob-password-1"})
        self.assertTrue(bob_info["admin"])
        self.assertFalse(any(x["id"] == "env:admin-home" for x in bob_info["libraries"]))
        self.assertFalse((self.local_root / "bob").exists())
        await self._api("/connect", {"library_id": "env:admin-home"}, 400)

        # Custom home_path inside local_roots works; outside local_roots fails without creating user
        await self._api("/exit", {})
        await self._api("/signin", {"name": "admin", "pw": "test-password"})
        await self._api(
            "/admin",
            {
                "action": "create",
                "name": "baduser",
                "pw": "bad-password-1",
                "home_path": str(self.folder / "outside_dir"),
            },
            400,
        )
        all_after_bad = await self._api("/admin", {})
        self.assertFalse(any(u["name"] == "baduser" for u in all_after_bad["users"]))

        custom_carol = self.local_root / "custom_carol_books"
        await self._api(
            "/admin",
            {
                "action": "create",
                "name": "carol",
                "pw": "carol-password-1",
                "home_path": str(custom_carol),
            },
        )
        self.assertTrue(custom_carol.is_dir())
        await self._api("/exit", {})
        carol_info = await self._api("/signin", {"name": "carol", "pw": "carol-password-1"})
        carol_home = next(x for x in carol_info["libraries"] if x["name"] == "默认书库")
        self.assertEqual(carol_home["path"], str(custom_carol.resolve()))

        # 9. Shared library items CANNOT be moved into independent space;
        #    personal library items (comic + novel) CAN be dropped in & restored.
        import zipfile

        (alice_home / "hidden_comic.cbz").write_bytes(b"")
        with zipfile.ZipFile(alice_home / "hidden_comic.cbz", "w") as zf:
            zf.writestr("1.jpg", _sample_jpeg_bytes("blue"))
        (alice_home / "hidden_novel.txt").write_bytes(b"secret novel text")

        # Verify shared library rejects moving items into independent space
        await self._api("/exit", {})
        await self._api("/signin", {"name": "alice", "pw": "alice-normal"})
        await self._api("/connect", {"library_id": shared_id})
        for _ in range(20):
            pub_books = await self._api("/books?start=0")
            if not pub_books["busy"]:
                break
            await asyncio.sleep(0.05)
        pub_key = next(b[0] for b in pub_books["items"] if b[1] == "pub.txt")
        self.assertTrue(pub_books["lib_shared"])
        await self._api("/private-items", {"keys": [pub_key], "private": True}, 400)

        # Connect normal alice to personal home library and refresh to pick up newly written files
        await self._api("/connect", {"library_id": home_id})
        await self._api("/refresh", {})
        for _ in range(20):
            books_res = await self._api("/books?start=0")
            if not books_res["busy"]:
                break
            await asyncio.sleep(0.05)
        self.assertFalse(books_res["lib_shared"])
        comic_key = next(b[0] for b in books_res["items"] if b[1] == "hidden_comic.cbz")
        novel_key = next(b[0] for b in books_res["items"] if b[1] == "hidden_novel.txt")

        # Normal session CANNOT restore hidden items (403)
        await self._api("/private-items", {"keys": [comic_key], "private": False}, 403)

        # Normal session CAN one-way drop-in items (returns empty private_items list)
        drop_res = await self._api(
            "/private-items", {"keys": [comic_key, novel_key], "private": True}
        )
        self.assertEqual(drop_res["private_items"], [])
        self.assertEqual(drop_res["moved"], 2)

        # Normal session CAN also one-way add an independent-space library (hidden from normal /me)
        normal_drop_dir = alice_home / "normal_drop_vault"
        normal_drop_dir.mkdir()
        r_drop_lib = await self._api(
            "/libraries",
            {
                "name": "单向移入库",
                "protocol": "local",
                "path": str(normal_drop_dir),
                "is_private": True,
            },
        )
        self.assertTrue(r_drop_lib["library"]["is_private"])
        self.assertFalse(any(x["name"] == "单向移入库" for x in r_drop_lib["libraries"]))

        # Verify dropped-in items vanished from normal session immediately
        books_after_drop = await self._api("/books?start=0")
        after_drop_keys = {b[0] for b in books_after_drop["items"]}
        self.assertNotIn(comic_key, after_drop_keys)
        self.assertNotIn(novel_key, after_drop_keys)

        # Private session sees both dropped-in items and dropped-in library
        await self._api("/exit", {})
        priv_info = await self._api("/signin", {"name": "alice", "pw": "alice-secret"})
        self.assertTrue(any(x["name"] == "单向移入库" for x in priv_info["libraries"]))
        await self._api("/connect", {"library_id": home_id})
        pm_res = await self._api(
            "/private-items", {"keys": [comic_key, novel_key], "private": True}
        )
        self.assertIn(comic_key, pm_res["private_items"])
        self.assertIn(novel_key, pm_res["private_items"])
        await self._api("/progress", {"key": novel_key, "page": 1})

        # Export default excludes, include_private=1 includes
        exp_no = await self._api("/profile/export")
        self.assertNotIn("private_items", exp_no)
        self.assertNotIn(novel_key, exp_no["progress"])
        exp_yes = await self._api("/profile/export?include_private=1")
        self.assertIn(comic_key, exp_yes["private_items"])
        self.assertIn(novel_key, exp_yes["private_items"])
        self.assertIn(novel_key, exp_yes["progress"])

        # Normal login: both hidden from /books and direct access returns 404
        await self._api("/exit", {})
        await self._api("/signin", {"name": "alice", "pw": "alice-normal"})
        await self._api("/connect", {"library_id": home_id})
        for _ in range(20):
            books_after = await self._api("/books?start=0")
            if not books_after["busy"]:
                break
            await asyncio.sleep(0.05)
        visible_names = [b[1] for b in books_after["items"]]
        self.assertNotIn("hidden_comic.cbz", visible_names)
        self.assertNotIn("hidden_novel.txt", visible_names)
        await self._api(f"/doc/{novel_key}", status=404)
        resp_img = await self.client.get(f"/image/{comic_key}/0", headers=self.headers)
        self.assertEqual(resp_img.status, 404)
        resp_dl = await self.client.get(f"/download/doc/{novel_key}", headers=self.headers)
        self.assertEqual(resp_dl.status, 404)

        # Private session removes them back out -> visible again in normal login
        await self._api("/exit", {})
        await self._api("/signin", {"name": "alice", "pw": "alice-secret"})
        await self._api("/connect", {"library_id": home_id})
        unpm_res = await self._api(
            "/private-items", {"keys": [comic_key, novel_key], "private": False}
        )
        self.assertNotIn(comic_key, unpm_res["private_items"])
        self.assertNotIn(novel_key, unpm_res["private_items"])
        await self._api("/exit", {})
        await self._api("/signin", {"name": "alice", "pw": "alice-normal"})
        await self._api("/connect", {"library_id": home_id})
        for _ in range(20):
            books_restored = await self._api("/books?start=0")
            if not books_restored["busy"]:
                break
            await asyncio.sleep(0.05)
        restored_names = [b[1] for b in books_restored["items"]]
        self.assertIn("hidden_comic.cbz", restored_names)
        self.assertIn("hidden_novel.txt", restored_names)

        # 8. Changing normal password rejects matching private pw, preserves private login
        await self._api("/exit", {})
        await self._api("/signin", {"name": "alice", "pw": "alice-normal"})
        await self._api(
            "/password",
            {"old": "alice-normal", "pw": "alice-secret"},
            400,
        )
        await self._api(
            "/password",
            {"old": "alice-normal", "pw": "alice-normal-2"},
        )
        await self._api("/exit", {})
        # Old normal pw rejected, new normal pw works, private pw still works!
        await self._api("/signin", {"name": "alice", "pw": "alice-normal"}, 403)
        await self._api("/signin", {"name": "alice", "pw": "alice-normal-2"})
        await self._api("/exit", {})
        priv_again = await self._api("/signin", {"name": "alice", "pw": "alice-secret"})
        self.assertTrue(priv_again["private_mode"])
        self.assertTrue(any(x["name"] == "我的私密库" for x in priv_again["libraries"]))

    async def test_virtual_all_and_private_only_views(self) -> None:
        await self._api("/signin", {"name": "admin", "pw": "test-password"})
        shared_dir = self.local_root / "pub_all"
        shared_dir.mkdir()
        (shared_dir / "public_doc.txt").write_bytes(b"public doc")
        await self._api(
            "/libraries",
            {
                "name": "公共库",
                "protocol": "local",
                "path": str(shared_dir),
                "owner": "",
                "allowed_users": "*",
            },
        )
        viewer_root = self.local_root / "viewer_root"
        home_dir = viewer_root / "home"
        vault_dir = viewer_root / "vault"
        home_dir.mkdir(parents=True)
        vault_dir.mkdir(parents=True)
        (home_dir / "home_doc.txt").write_bytes(b"home doc")
        (vault_dir / "vault_doc.txt").write_bytes(b"vault doc")
        await self._api(
            "/admin",
            {
                "action": "create",
                "name": "viewer",
                "pw": "viewer-norm",
                "editor": True,
                "local_roots": f"{home_dir},{vault_dir}",
                "home_path": str(home_dir),
            },
        )

        await self._api("/exit", {})
        await self._api("/signin", {"name": "viewer", "pw": "viewer-norm"})
        await self._api(
            "/private-password",
            {"action": "set", "normal_pw": "viewer-norm", "pw": "viewer-priv"},
        )

        # Normal session: virtual:private forbidden, virtual:all merges home + public
        await self._api("/connect", {"library_id": "virtual:private"}, 403)
        conn_all = await self._api("/connect", {"library_id": "virtual:all"})
        self.assertEqual(conn_all["library_id"], "virtual:all")
        for _ in range(25):
            all_books = await self._api("/books?start=0")
            if not all_books["busy"]:
                break
            await asyncio.sleep(0.05)
        all_names = {b[1] for b in all_books["items"]}
        self.assertIn("public_doc.txt", all_names)
        self.assertIn("home_doc.txt", all_names)

        # Mark public_doc as individually private in private mode and add vault library
        await self._api("/exit", {})
        await self._api("/signin", {"name": "viewer", "pw": "viewer-priv"})
        await self._api(
            "/libraries",
            {
                "name": "私密库",
                "protocol": "local",
                "path": str(vault_dir),
                "is_private": True,
            },
        )
        pub_key = next(b[0] for b in all_books["items"] if b[1] == "public_doc.txt")
        await self._api("/private-items", {"key": pub_key, "private": True})

        # Connect virtual:all in private mode: sees all 3 + item_sources tags
        await self._api("/connect", {"library_id": "virtual:all"})
        for _ in range(25):
            pv_all = await self._api("/books?start=0")
            if not pv_all["busy"]:
                break
            await asyncio.sleep(0.05)
        pv_all_names = {b[1] for b in pv_all["items"]}
        self.assertIn("public_doc.txt", pv_all_names)
        self.assertIn("home_doc.txt", pv_all_names)
        self.assertIn("vault_doc.txt", pv_all_names)
        self.assertTrue(pv_all["item_sources"])

        # Reading doc inside virtual:all works; upload rejected cleanly
        doc_res = await self._api(f"/doc/{pub_key}")
        self.assertEqual(doc_res["text"], "public doc")
        up_resp = await self.client.post(
            "/upload", headers=self.headers, data={"file": b"hi"}
        )
        self.assertEqual(up_resp.status, 400)

        # Connect virtual:private: shows ONLY vault_doc.txt + marked public_doc.txt
        await self._api("/connect", {"library_id": "virtual:private"})
        for _ in range(25):
            pv_only = await self._api("/books?start=0")
            if not pv_only["busy"]:
                break
            await asyncio.sleep(0.05)
        pv_only_names = {b[1] for b in pv_only["items"]}
        self.assertIn("vault_doc.txt", pv_only_names)
        self.assertIn("public_doc.txt", pv_only_names)
        self.assertNotIn("home_doc.txt", pv_only_names)

        # Normal login virtual:all hides both vault_doc and marked public_doc
        await self._api("/exit", {})
        await self._api("/signin", {"name": "viewer", "pw": "viewer-norm"})
        await self._api("/connect", {"library_id": "virtual:all"})
        for _ in range(25):
            norm_all = await self._api("/books?start=0")
            if not norm_all["busy"]:
                break
            await asyncio.sleep(0.05)
        norm_names = {b[1] for b in norm_all["items"]}
        self.assertIn("home_doc.txt", norm_names)
        self.assertNotIn("vault_doc.txt", norm_names)
        self.assertNotIn("public_doc.txt", norm_names)

    async def test_reverse_proxy_origin_checks(self) -> None:
        # 1. Default HTTP mode (trust_proxy=False, tls_enabled=False) behind HTTPS proxy with same Host
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            cfg_http = Config(
                host="0.0.0.0",
                port=8443,
                allowed_client_nets=(ipaddress.ip_network("127.0.0.0/8"),),
                state_dir=state,
                tls_enabled=False,
                trust_proxy=False,
                cookie_secure=False,
            )
            app_http = create_app(cfg_http)
            app_http[ACCOUNTS_KEY].create_user("admin", "pw-1", admin=True, editor=True)
            async with TestClient(TestServer(app_http)) as cli:
                r_ok = await cli.post(
                    "/signin",
                    headers={
                        "Host": "moyu.example.com",
                        "Origin": "https://moyu.example.com",
                        "X-Forwarded-Proto": "https",
                        "X-Moyu": "1",
                    },
                    json={"name": "admin", "pw": "pw-1"},
                )
                self.assertEqual(r_ok.status, 200)

                r_bad = await cli.post(
                    "/signin",
                    headers={
                        "Host": "moyu.example.com",
                        "Origin": "https://evil.example.com",
                        "X-Forwarded-Proto": "https",
                        "X-Moyu": "1",
                    },
                    json={"name": "admin", "pw": "pw-1"},
                )
                self.assertEqual(r_bad.status, 403)
                body_bad = await r_bad.json()
                self.assertIn("同源校验失败", body_bad["error"])

        # 2. trust_proxy=True with X-Forwarded-Host and X-Forwarded-Port
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            cfg_proxy = Config(
                host="0.0.0.0",
                port=8443,
                allowed_client_nets=(ipaddress.ip_network("127.0.0.0/8"),),
                state_dir=state,
                tls_enabled=False,
                trust_proxy=True,
                cookie_secure=True,
            )
            app_proxy = create_app(cfg_proxy)
            app_proxy[ACCOUNTS_KEY].create_user("admin", "pw-1", admin=True, editor=True)
            async with TestClient(TestServer(app_proxy)) as cli:
                r1 = await cli.post(
                    "/signin",
                    headers={
                        "Host": "127.0.0.1:8443",
                        "Origin": "https://moyu.example.com:9443",
                        "X-Forwarded-Proto": "https",
                        "X-Forwarded-Host": "moyu.example.com:9443",
                        "X-Moyu": "1",
                    },
                    json={"name": "admin", "pw": "pw-1"},
                )
                self.assertEqual(r1.status, 200)

                r2 = await cli.post(
                    "/signin",
                    headers={
                        "Host": "moyu.example.com",
                        "Origin": "https://moyu.example.com:9443",
                        "X-Forwarded-Proto": "https",
                        "X-Forwarded-Port": "9443",
                        "X-Moyu": "1",
                    },
                    json={"name": "admin", "pw": "pw-1"},
                )
                self.assertEqual(r2.status, 200)

                r3 = await cli.post(
                    "/signin",
                    headers={
                        "Host": "moyu.example.com",
                        "Origin": "https://evil.example.com",
                        "X-Forwarded-Proto": "https",
                        "X-Moyu": "1",
                    },
                    json={"name": "admin", "pw": "pw-1"},
                )
                self.assertEqual(r3.status, 403)
                self.assertIn("同源校验失败", (await r3.json())["error"])

        # 3. Default Config.from_env behind reverse proxy (IPv4/IPv6, high-port, barebones proxy, dual Cookie Secure)
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            cfg_default = Config.from_env({"MOYU_STATE_DIR": str(state)})
            app_def = create_app(cfg_default)
            app_def[ACCOUNTS_KEY].create_user("admin", "pw-1", admin=True, editor=True)
            async with TestClient(TestServer(app_def)) as cli:
                # Public IPv4 forwarded by local/LAN proxy
                r_v4 = await cli.post(
                    "/signin",
                    headers={
                        "Host": "moyu.example.com",
                        "Origin": "https://moyu.example.com",
                        "X-Forwarded-For": "203.0.113.45",
                        "X-Forwarded-Proto": "https",
                        "X-Moyu": "1",
                    },
                    json={"name": "admin", "pw": "pw-1"},
                )
                self.assertEqual(r_v4.status, 200)
                self.assertTrue(bool(r_v4.cookies["moyu2"].get("secure")))

                # Public IPv6 forwarded by local/LAN proxy
                r_v6 = await cli.post(
                    "/signin",
                    headers={
                        "Host": "moyu.example.com",
                        "Origin": "https://moyu.example.com",
                        "X-Forwarded-For": "240e:345:1::1",
                        "X-Forwarded-Proto": "https",
                        "X-Moyu": "1",
                    },
                    json={"name": "admin", "pw": "pw-1"},
                )
                self.assertEqual(r_v6.status, 200)

                # Plain HTTP LAN login gets non-Secure cookie in auto mode
                r_lan = await cli.post(
                    "/signin",
                    headers={
                        "Host": "192.168.1.10:8443",
                        "Origin": "http://192.168.1.10:8443",
                        "X-Moyu": "1",
                    },
                    json={"name": "admin", "pw": "pw-1"},
                )
                self.assertEqual(r_lan.status, 200)
                self.assertFalse(bool(r_lan.cookies["moyu2"].get("secure")))

                # High-port proxy without X-Forwarded-Port
                r_hp = await cli.post(
                    "/signin",
                    headers={
                        "Host": "moyu.example.com",
                        "Origin": "https://moyu.example.com:18443",
                        "X-Forwarded-Proto": "https",
                        "X-Moyu": "1",
                    },
                    json={"name": "admin", "pw": "pw-1"},
                )
                self.assertEqual(r_hp.status, 200)

                # Barebones proxy rewriting Host with no X-Forwarded-Host/Proto, browser sends Sec-Fetch-Site: same-origin
                r_bare = await cli.post(
                    "/signin",
                    headers={
                        "Host": "127.0.0.1:8443",
                        "Origin": "https://moyu.example.com:18443",
                        "Sec-Fetch-Site": "same-origin",
                        "X-Moyu": "1",
                    },
                    json={"name": "admin", "pw": "pw-1"},
                )
                self.assertEqual(r_bare.status, 200)
                self.assertTrue(bool(r_bare.cookies["moyu2"].get("secure")))

                # Cross-site attack rejected even with matching Origin
                r_xs = await cli.post(
                    "/signin",
                    headers={
                        "Host": "moyu.example.com",
                        "Origin": "https://moyu.example.com",
                        "Sec-Fetch-Site": "cross-site",
                        "X-Forwarded-Proto": "https",
                        "X-Moyu": "1",
                    },
                    json={"name": "admin", "pw": "pw-1"},
                )
                self.assertEqual(r_xs.status, 403)

                # Mismatched Origin without Sec-Fetch-Site: same-origin rejected
                r_evil = await cli.post(
                    "/signin",
                    headers={
                        "Host": "moyu.example.com",
                        "Origin": "https://evil.example.com",
                        "X-Forwarded-Proto": "https",
                        "X-Moyu": "1",
                    },
                    json={"name": "admin", "pw": "pw-1"},
                )
                self.assertEqual(r_evil.status, 403)

    async def test_system_config_hot_reload_and_anti_lockout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            cfg = Config(
                host="0.0.0.0",
                port=8443,
                allowed_client_nets=(ipaddress.ip_network("127.0.0.0/8"),),
                allowed_nas_nets=(ipaddress.ip_network("192.168.0.0/16"),),
                state_dir=state,
                tls_enabled=False,
                trust_proxy=False,
                cookie_secure=False,
                cookie_secure_mode="auto",
                log_level="INFO",
            )
            app = create_app(cfg)
            app[ACCOUNTS_KEY].create_user("admin", "adm-pw", admin=True, editor=True)
            app[ACCOUNTS_KEY].create_user("bob", "bob-pw", admin=False, editor=False)

            hdrs = {
                "Host": "127.0.0.1:8443",
                "Origin": "http://127.0.0.1:8443",
                "X-Moyu": "1",
            }
            async with TestClient(TestServer(app)) as cli:
                # Non-admin denied
                rb = await cli.post(
                    "/signin", headers=hdrs, json={"name": "bob", "pw": "bob-pw"}
                )
                self.assertEqual(rb.status, 200)
                bob_hdrs = {**hdrs, "Cookie": "moyu2=" + rb.cookies["moyu2"].value}
                self.assertEqual(
                    (await cli.get("/system/config", headers=bob_hdrs)).status, 403
                )
                self.assertEqual(
                    (
                        await cli.post(
                            "/system/config", headers=bob_hdrs, json={"log_level": "DEBUG"}
                        )
                    ).status,
                    403,
                )

                # Admin login
                ra = await cli.post(
                    "/signin", headers=hdrs, json={"name": "admin", "pw": "adm-pw"}
                )
                self.assertEqual(ra.status, 200)
                adm_hdrs = {**hdrs, "Cookie": "moyu2=" + ra.cookies["moyu2"].value}

                # Defaults
                r_get = await cli.get("/system/config", headers=adm_hdrs)
                self.assertEqual(r_get.status, 200)
                data = await r_get.json()
                self.assertEqual(data["overridden"], [])
                self.assertFalse(data["trust_proxy"])
                self.assertEqual(data["cookie_secure_mode"], "auto")
                self.assertEqual(data["log_level"], "INFO")

                # Anti-lockout: reject client net excluding 127.0.0.1
                r_lock_ip = await cli.post(
                    "/system/config",
                    headers=adm_hdrs,
                    json={"allowed_client_nets": "10.0.0.0/8"},
                )
                self.assertEqual(r_lock_ip.status, 400)
                self.assertIn("防锁死", (await r_lock_ip.json())["error"])
                self.assertEqual(
                    app[CONFIG_KEY].allowed_client_nets,
                    (ipaddress.ip_network("127.0.0.0/8"),),
                )

                # Anti-lockout: reject allowed_hosts excluding current Host
                r_lock_host = await cli.post(
                    "/system/config",
                    headers=adm_hdrs,
                    json={"allowed_hosts": "other.invalid"},
                )
                self.assertEqual(r_lock_host.status, 400)
                self.assertIn("防锁死", (await r_lock_host.json())["error"])
                self.assertEqual(app[CONFIG_KEY].allowed_hosts, ())

                # Hot-reload update across all 9 fields
                r_upd = await cli.post(
                    "/system/config",
                    headers=adm_hdrs,
                    json={
                        "trust_proxy": True,
                        "cookie_secure_mode": "false",
                        "allowed_hosts": "127.0.0.1:8443, moyu.local",
                        "allowed_client_nets": "127.0.0.0/8, 192.168.0.0/16",
                        "allowed_nas_nets": "10.0.0.0/8, 192.168.0.0/16",
                        "allow_public_webdav": True,
                        "webdav_verify_tls": False,
                        "default_user_local_roots": "/library/{user}",
                        "log_level": "DEBUG",
                    },
                )
                self.assertEqual(r_upd.status, 200)
                upd = await r_upd.json()
                self.assertTrue(upd["trust_proxy"])
                self.assertEqual(upd["cookie_secure_mode"], "false")
                self.assertFalse(upd["cookie_secure_effective"])
                self.assertEqual(len(upd["overridden"]), 9)
                self.assertTrue(app[CONFIG_KEY].trust_proxy)
                self.assertTrue(app[CONFIG_KEY].allow_public_webdav)
                self.assertFalse(app[CONFIG_KEY].webdav_verify_tls)
                self.assertEqual(app[CONFIG_KEY].log_level, "DEBUG")

            # Persistence across fresh create_app()
            cfg_fresh = Config(
                host="0.0.0.0",
                port=8443,
                allowed_client_nets=(ipaddress.ip_network("127.0.0.0/8"),),
                allowed_nas_nets=(ipaddress.ip_network("192.168.0.0/16"),),
                state_dir=state,
                tls_enabled=False,
                trust_proxy=False,
                cookie_secure=False,
                cookie_secure_mode="auto",
                log_level="INFO",
            )
            app2 = create_app(cfg_fresh)
            self.assertTrue(app2[CONFIG_KEY].trust_proxy)
            self.assertEqual(app2[CONFIG_KEY].cookie_secure_mode, "false")
            self.assertFalse(app2[CONFIG_KEY].cookie_secure)
            self.assertEqual(app2[CONFIG_KEY].allowed_hosts, ("127.0.0.1:8443", "moyu.local"))
            self.assertTrue(app2[CONFIG_KEY].allow_public_webdav)
            self.assertFalse(app2[CONFIG_KEY].webdav_verify_tls)
            self.assertEqual(app2[CONFIG_KEY].default_user_local_roots, "/library/{user}")
            self.assertEqual(app2[CONFIG_KEY].log_level, "DEBUG")

            # Clearing allowed_client_nets to empty string allows all clients and persists across restart
            async with TestClient(TestServer(app2)) as cli2:
                ra2 = await cli2.post(
                    "/signin", headers=hdrs, json={"name": "admin", "pw": "adm-pw"}
                )
                self.assertEqual(ra2.status, 200)
                adm_hdrs2 = {**hdrs, "Cookie": "moyu2=" + ra2.cookies["moyu2"].value}

                r_clr = await cli2.post(
                    "/system/config",
                    headers=adm_hdrs2,
                    json={"allowed_client_nets": ""},
                )
                self.assertEqual(r_clr.status, 200)
                self.assertEqual((await r_clr.json())["allowed_client_nets"], "")
                self.assertEqual(app2[CONFIG_KEY].allowed_client_nets, ())

            cfg_fresh3 = Config(
                host="0.0.0.0",
                port=8443,
                allowed_client_nets=(ipaddress.ip_network("127.0.0.0/8"),),
                allowed_nas_nets=(ipaddress.ip_network("192.168.0.0/16"),),
                state_dir=state,
                tls_enabled=False,
                trust_proxy=False,
                cookie_secure=False,
                cookie_secure_mode="auto",
                log_level="INFO",
            )
            app3 = create_app(cfg_fresh3)
            self.assertEqual(app3[CONFIG_KEY].allowed_client_nets, ())

            # Reset back to env defaults
            async with TestClient(TestServer(app3)) as cli3:
                ra3 = await cli3.post(
                    "/signin", headers=hdrs, json={"name": "admin", "pw": "adm-pw"}
                )
                self.assertEqual(ra3.status, 200)
                adm_hdrs3 = {**hdrs, "Cookie": "moyu2=" + ra3.cookies["moyu2"].value}
                r_rst = await cli3.post(
                    "/system/config", headers=adm_hdrs3, json={"reset": True}
                )
                self.assertEqual(r_rst.status, 200)
                rst = await r_rst.json()
                self.assertEqual(rst["overridden"], [])
                self.assertFalse(rst["trust_proxy"])
                self.assertEqual(rst["cookie_secure_mode"], "auto")
                self.assertEqual(rst["allowed_hosts"], "")
                self.assertFalse(rst["allow_public_webdav"])
                self.assertTrue(rst["webdav_verify_tls"])
                self.assertEqual(rst["default_user_local_roots"], "none")
                self.assertEqual(rst["log_level"], "INFO")

    async def test_admin_cannot_view_connect_or_delete_other_user_libraries(self) -> None:
        await self._api("/signin", {"name": "admin", "pw": "test-password"})
        bob_home = self.local_root / "bob"
        bob_home.mkdir()
        bob_extra = self.local_root / "bob_extra"
        bob_extra.mkdir()

        # Create bob with auto-assigned home library
        await self._api(
            "/admin",
            {
                "action": "create",
                "name": "bob",
                "pw": "bob-pw",
                "editor": False,
                "home_path": str(bob_home),
                "local_roots": str(self.local_root),
            },
        )
        # Bob signs in and creates his own personal library
        await self._api("/exit", {})
        await self._api("/signin", {"name": "bob", "pw": "bob-pw"})
        r_bob_create = await self._api(
            "/libraries",
            {
                "name": "Bob私藏",
                "protocol": "local",
                "path": str(bob_extra),
            },
        )
        bob_extra_id = str(r_bob_create["library"]["id"])
        bob_home_lib = next(
            x for x in r_bob_create["libraries"] if x["path"] == str(bob_home.resolve())
        )
        bob_home_id = str(bob_home_lib["id"])

        # Admin signs in: cannot see, connect to, or individually delete bob's libraries
        await self._api("/exit", {})
        await self._api("/signin", {"name": "admin", "pw": "test-password"})
        adm_libs = await self._api("/libraries?scope=admin")
        adm_ids = {str(x["id"]) for x in adm_libs["libraries"]}
        self.assertNotIn(bob_home_id, adm_ids)
        self.assertNotIn(bob_extra_id, adm_ids)

        await self._api("/connect", {"library_id": bob_extra_id}, status=400)
        await self._api("/connect", {"library_id": bob_home_id}, status=400)
        await self._api("/libraries/delete", {"id": bob_extra_id}, status=400)
        await self._api("/libraries/delete", {"id": bob_home_id}, status=400)

        # Admin deleting bob as a whole cascades and removes bob's libraries
        await self._api("/admin", {"action": "delete", "name": "bob"})
        from moyu.server import DB_KEY

        leftover = (
            self.app[DB_KEY]
            .execute("SELECT id FROM libraries WHERE owner = 'bob'")
            .fetchall()
        )
        self.assertEqual(leftover, [])

    async def test_regular_user_can_create_public_library_within_own_roots(self) -> None:
        await self._api("/signin", {"name": "admin", "pw": "test-password"})
        bob_root = self.local_root / "bob_root"
        bob_share = bob_root / "shared_with_all"
        outside_dir = self.local_root / "other_secret"
        bob_share.mkdir(parents=True)
        outside_dir.mkdir(parents=True)

        await self._api(
            "/admin",
            {
                "action": "create",
                "name": "bob",
                "pw": "bob-pw",
                "editor": False,
                "local_roots": str(bob_root),
            },
        )
        await self._api(
            "/admin",
            {
                "action": "create",
                "name": "carol",
                "pw": "carol-pw",
                "editor": False,
                "local_roots": "",
            },
        )

        # Bob cannot share a folder outside his authorized roots
        await self._api("/exit", {})
        await self._api("/signin", {"name": "bob", "pw": "bob-pw"})
        await self._api(
            "/libraries",
            {
                "name": "越权共享",
                "protocol": "local",
                "path": str(outside_dir),
                "is_public": True,
            },
            status=400,
        )

        # Bob creates a public library inside his own authorized root
        r_pub = await self._api(
            "/libraries",
            {
                "name": "Bob共享库",
                "protocol": "local",
                "path": str(bob_share),
                "is_public": True,
            },
        )
        pub_id = str(r_pub["library"]["id"])
        self.assertEqual(r_pub["library"]["owner"], "")
        self.assertTrue(r_pub["library"]["can_delete"])

        # Carol can see and connect, but cannot delete Bob's public library
        await self._api("/exit", {})
        carol_me = await self._api("/signin", {"name": "carol", "pw": "carol-pw"})
        carol_pub = next(x for x in carol_me["libraries"] if str(x["id"]) == pub_id)
        self.assertFalse(carol_pub["can_delete"])
        await self._api("/connect", {"library_id": pub_id})
        await self._api("/libraries/delete", {"id": pub_id}, status=403)

        # Admin can also see and connect to Bob's public library
        await self._api("/exit", {})
        await self._api("/signin", {"name": "admin", "pw": "test-password"})
        adm_libs = await self._api("/libraries?scope=admin")
        self.assertTrue(any(str(x["id"]) == pub_id for x in adm_libs["libraries"]))
        await self._api("/connect", {"library_id": pub_id})

        # Bob (the creator) can delete his own public library
        await self._api("/exit", {})
        await self._api("/signin", {"name": "bob", "pw": "bob-pw"})
        await self._api("/libraries/delete", {"id": pub_id})

    async def test_document_shelves_and_favorites(self):
        doc_path = self.local_root / "reading_note.txt"
        doc_path.write_text("hello unified shelves", encoding="utf-8")
        await self._api("/signin", {"name": "admin", "pw": "test-password"})
        await self._api(
            "/connect",
            {"protocol": "local", "path": str(self.local_root)},
        )
        books = await self._api("/books?start=0")
        while books["busy"]:
            await asyncio.sleep(0.05)
            books = await self._api("/books?start=0")
        doc_item = next(item for item in books["items"] if item[1] == "reading_note.txt")
        doc_key = doc_item[0]
        self.assertEqual(doc_item[2], 0)
        self.assertEqual(doc_item[3], "txt")

        # Create shelf and organize document via favorite, save, and batch
        await self._api("/shelves", {"action": "create", "name": "文档合集"})
        fav_res = await self._api("/shelves", {"action": "favorite", "key": doc_key})
        self.assertTrue(fav_res["meta"][doc_key]["favorite"])

        save_res = await self._api(
            "/shelves",
            {"action": "save", "key": doc_key, "name": "文档合集", "tags": []},
        )
        self.assertEqual(save_res["meta"][doc_key]["shelf"], "文档合集")
        self.assertTrue(save_res["meta"][doc_key]["favorite"])

        batch_res = await self._api(
            "/shelves",
            {"action": "batch", "op": "shelf", "keys": [doc_key], "name": "文档合集"},
        )
        self.assertEqual(batch_res["meta"][doc_key]["shelf"], "文档合集")

        refreshed = await self._api("/books?start=0")
        self.assertIn(doc_key, refreshed["meta"])
        self.assertTrue(refreshed["meta"][doc_key]["favorite"])
        self.assertEqual(refreshed["meta"][doc_key]["shelf"], "文档合集")

    async def test_progress_visibility_across_normal_and_full_space(self):
        norm_dir = self.local_root / "alice_norm"
        priv_dir = self.local_root / "alice_priv"
        norm_dir.mkdir(parents=True)
        priv_dir.mkdir(parents=True)
        for folder, title in ((norm_dir, "NormalBook"), (priv_dir, "SecretBook")):
            cbz = folder / f"{title}.cbz"
            with zipfile.ZipFile(cbz, "w") as zf:
                zf.writestr("1.jpg", _sample_jpeg_bytes("red"))
                zf.writestr("2.jpg", _sample_jpeg_bytes("blue"))
                zf.writestr("3.jpg", _sample_jpeg_bytes("green"))
        extra_norm = norm_dir / "MovedBook.cbz"
        with zipfile.ZipFile(extra_norm, "w") as zf:
            zf.writestr("1.jpg", _sample_jpeg_bytes("yellow"))
            zf.writestr("2.jpg", _sample_jpeg_bytes("purple"))

        await self._api("/signin", {"name": "admin", "pw": "test-password"})
        await self._api(
            "/admin",
            {
                "action": "create",
                "name": "puser",
                "pw": "normal-pw",
                "editor": True,
                "local_roots": str(self.local_root),
            },
        )
        await self._api("/exit", {})
        await self._api("/signin", {"name": "puser", "pw": "normal-pw"})
        await self._api(
            "/private-password",
            {"action": "set", "normal_pw": "normal-pw", "pw": "full-pw"},
        )
        r_norm = await self._api(
            "/libraries",
            {"name": "普通库", "protocol": "local", "path": str(norm_dir)},
        )
        norm_id = r_norm["library"]["id"]
        r_priv = await self._api(
            "/libraries",
            {
                "name": "隐私库",
                "protocol": "local",
                "path": str(priv_dir),
                "is_private": True,
            },
        )
        priv_id = r_priv["library"]["id"]

        # 1. Read a normal book during Normal Login
        await self._api("/connect", {"library_id": norm_id})
        nb = await self._api("/books?start=0")
        while nb["busy"]:
            await asyncio.sleep(0.05)
            nb = await self._api("/books?start=0")
        norm_key = next(x[0] for x in nb["items"] if "NormalBook" in x[1])
        moved_key = next(x[0] for x in nb["items"] if "MovedBook" in x[1])
        await self._api("/progress", {"key": norm_key, "page": 2, "time": 1000000})
        await self._api("/progress", {"key": moved_key, "page": 1, "time": 1000000})

        # 2. Switch to Full Space login: normal progress appears in both single lib and virtual:all
        await self._api("/exit", {})
        await self._api("/signin", {"name": "puser", "pw": "full-pw"})
        await self._api("/connect", {"library_id": "virtual:all"})
        vb = await self._api("/books?start=0")
        self.assertEqual(vb["progress"][norm_key]["page"], 2)
        self.assertEqual(vb["progress"][moved_key]["page"], 1)

        # Read a normal book further in Full Space -> syncs back to Normal Login
        await self._api("/progress", {"key": norm_key, "page": 3, "time": 2000000})

        # Read a privacy-library book in Full Space
        await self._api("/connect", {"library_id": priv_id})
        pb = await self._api("/books?start=0")
        while pb["busy"]:
            await asyncio.sleep(0.05)
            pb = await self._api("/books?start=0")
        priv_key = next(x[0] for x in pb["items"] if "SecretBook" in x[1])
        await self._api("/progress", {"key": priv_key, "page": 2, "time": 2000000})

        # Back in virtual:all immediately on start=0: privacy progress is visible & marked private
        await self._api("/connect", {"library_id": "virtual:all"})
        vb2 = await self._api("/books?start=0")
        self.assertEqual(vb2["progress"][priv_key]["page"], 2)
        self.assertIn(priv_key, vb2["private_progress"])
        self.assertNotIn(norm_key, vb2["private_progress"])

        # Move a normal book into privacy space
        await self._api("/private-items", {"keys": [moved_key], "private": True})
        vb3 = await self._api("/books?start=0")
        self.assertEqual(vb3["progress"][moved_key]["page"], 1)
        self.assertIn(moved_key, vb3["private_progress"])

        # 3. Back in Normal Login: normal book reflects page 3; privacy-only records stay hidden
        await self._api("/exit", {})
        await self._api("/signin", {"name": "puser", "pw": "normal-pw"})
        await self._api("/connect", {"library_id": norm_id})
        nb2 = await self._api("/books?start=0")
        self.assertEqual(nb2["progress"][norm_key]["page"], 3)
        self.assertNotIn(priv_key, nb2["progress"])
        self.assertNotIn(moved_key, nb2["progress"])

        # 4. Move moved_key back to normal space -> progress reappears in Normal Login
        await self._api("/exit", {})
        await self._api("/signin", {"name": "puser", "pw": "full-pw"})
        await self._api("/connect", {"library_id": "virtual:all"})
        await self._api("/private-items", {"keys": [moved_key], "private": False})
        await self._api("/exit", {})
        await self._api("/signin", {"name": "puser", "pw": "normal-pw"})
        await self._api("/connect", {"library_id": norm_id})
        nb3 = await self._api("/books?start=0")
        self.assertEqual(nb3["progress"][moved_key]["page"], 1)

    async def test_multi_source_library_fault_isolation_and_mkdir(self):
        # Set up admin default home and add a 2nd missing source directly to env:admin-home
        admin_default = self.local_root / "admin" / "default"
        admin_default.mkdir(parents=True)
        (admin_default / "home_note.txt").write_text("from default", encoding="utf-8")
        missing_src = self.local_root / "admin" / "extra_disk"

        await self._api("/signin", {"name": "admin", "pw": "test-password"})
        add_home = await self._api(
            "/libraries/env:admin-home/sources",
            {"protocol": "local", "path": str(missing_src)},
        )
        home_lib = add_home["library"]
        home_id = home_lib["id"]
        self.assertNotEqual(home_id, "env:admin-home")
        self.assertEqual(home_lib["source_count"], 2)
        self.assertEqual(home_lib["ready_count"], 1)
        self.assertEqual(home_lib["fault_count"], 1)
        self.assertTrue(home_lib["exists"])

        # Connect to multi-source library: ready source works AND fault is accurately reported
        await self._api("/connect", {"library_id": home_id})
        books = await self._api("/books?start=0")
        while books["busy"]:
            await asyncio.sleep(0.05)
            books = await self._api("/books?start=0")
        self.assertEqual([b[1] for b in books["items"]], ["home_note.txt"])
        self.assertEqual(len(books["source_errors"]), 1)
        self.assertEqual(books["source_errors"][0]["path"], str(missing_src.resolve()))

        # Admin creates the missing empty directory on demand
        missing_sid = next(s["id"] for s in home_lib["sources"] if not s["exists"])
        mk_res = await self._api(
            f"/libraries/{home_id}/sources/mkdir",
            {"source_id": missing_sid},
        )
        self.assertTrue(missing_src.is_dir())
        self.assertEqual(mk_res["library"]["ready_count"], 2)
        self.assertEqual(mk_res["library"]["fault_count"], 0)
        (missing_src / "second_disk.txt").write_text("from second", encoding="utf-8")

        # Reconnect picks up the newly mounted/created source with zero errors
        await self._api("/connect", {"library_id": home_id})
        books2 = await self._api("/books?start=0")
        while books2["busy"]:
            await asyncio.sleep(0.05)
            books2 = await self._api("/books?start=0")
        self.assertEqual(
            sorted(b[1] for b in books2["items"]),
            ["home_note.txt", "second_disk.txt"],
        )
        self.assertEqual(books2["source_errors"], [])

        # Removing the 2nd source works; removing the last remaining source returns 400
        del_res = await self._api(
            f"/libraries/{home_id}/sources/delete",
            {"source_id": missing_sid},
        )
        self.assertEqual(del_res["library"]["source_count"], 1)
        last_sid = del_res["library"]["sources"][0]["id"]
        await self._api(
            f"/libraries/{home_id}/sources/delete",
            {"source_id": last_sid},
            status=400,
        )

        # Admin cannot add, delete, or mkdir sources on another user's personal library
        alice_dir = self.local_root / "alice_own" / "default"
        alice_dir.mkdir(parents=True)
        await self._api(
            "/admin",
            {
                "action": "create",
                "name": "alice_m",
                "pw": "alice-pw",
                "editor": True,
                "home_path": str(alice_dir),
            },
        )
        await self._api("/exit", {})
        alice_me = await self._api("/signin", {"name": "alice_m", "pw": "alice-pw"})
        alice_lib_id = next(x["id"] for x in alice_me["libraries"] if x["name"] == "默认书库")
        alice_src_id = next(x["sources"][0]["id"] for x in alice_me["libraries"] if x["id"] == alice_lib_id)

        await self._api("/exit", {})
        await self._api("/signin", {"name": "admin", "pw": "test-password"})
        await self._api(
            f"/libraries/{alice_lib_id}/sources",
            {"protocol": "local", "path": str(self.local_root / "intrude")},
            status=400,
        )
        await self._api(
            f"/libraries/{alice_lib_id}/sources/delete",
            {"source_id": alice_src_id},
            status=400,
        )
        await self._api(
            f"/libraries/{alice_lib_id}/sources/mkdir",
            {"source_id": alice_src_id},
            status=400,
        )

    async def test_admin_rename_and_password_self_and_others(self) -> None:
        from moyu.server import ACCOUNTS_KEY, CONFIG_KEY, DB_KEY, VARIANTS_KEY

        await self._api("/signin", {"name": "admin", "pw": "test-password"})

        # Create a regular user and a second admin
        bob_dir = self.local_root / "bob_rename"
        bob_dir.mkdir(parents=True)
        await self._api(
            "/admin",
            {
                "action": "create",
                "name": "bob",
                "pw": "bob-old-pw",
                "editor": True,
                "home_path": str(bob_dir),
            },
        )
        # Seed a shared library with allowed_users containing bob
        shared_dir = self.local_root / "shared_rename"
        shared_dir.mkdir(parents=True)
        await self._api(
            "/libraries",
            {
                "name": "SharedR",
                "protocol": "local",
                "path": str(shared_dir),
                "allowed_users": "bob, charlie",
            },
        )
        # Seed user-owned rows & variant sidecar dir for bob
        db = self.app[DB_KEY]
        variants = self.app[VARIANTS_KEY]
        old_vdir = variants._scope_dir("user:bob") / "book1" / "zh-hans"
        old_vdir.mkdir(parents=True)
        (old_vdir / "0001.webp").write_bytes(b"RIFF\x00\x00\x00\x00WEBP")
        with db._lock, db.conn:
            db.conn.execute(
                "INSERT INTO shelves(owner, name, is_private) VALUES('bob', 'FavShelf', 0)"
            )
            db.conn.execute(
                "INSERT INTO catalog(owner, book, shelf, author, intro, tags) "
                "VALUES('bob', 'book1', 'FavShelf', 'Author', 'Intro', '[]')"
            )
            db.conn.execute(
                "INSERT INTO progress(owner, item, page, stamp, is_private) "
                "VALUES('bob', 'book1', 5, 1.0, 0)"
            )
            db.conn.execute(
                "INSERT INTO bookmarks(owner, book, page, note, stamp, is_private) "
                "VALUES('bob', 'book1', 5, 'note', 1.0, 0)"
            )
            db.conn.execute(
                "INSERT INTO book_variants(scope, book, lang, lang_slug, status, total_pages, done_pages) "
                "VALUES('user:bob', 'book1', '简体中文', 'zh-hans', 'done', 1, 1)"
            )

        # Sign in bob in a second session to verify revocation on rename
        bob_sess_count_before = len(
            [s for s in self.app[ACCOUNTS_KEY].logins.values() if s["name"] == "bob"]
        )
        self.assertEqual(bob_sess_count_before, 0)

        # Admin renames bob -> robert
        ren_other = await self._api(
            "/admin", {"action": "rename", "name": "bob", "new_name": "robert"}
        )
        self.assertEqual(ren_other["renamed"], {"old": "bob", "new": "robert"})
        self.assertEqual(ren_other["self_name"], "admin")
        self.assertIsNone(db.execute("SELECT 1 FROM users WHERE name='bob'").fetchone())
        self.assertIsNotNone(db.execute("SELECT 1 FROM users WHERE name='robert'").fetchone())
        self.assertEqual(
            db.execute("SELECT owner FROM shelves WHERE name='FavShelf'").fetchone()["owner"],
            "robert",
        )
        self.assertEqual(
            db.execute("SELECT owner FROM catalog WHERE book='book1'").fetchone()["owner"],
            "robert",
        )
        self.assertEqual(
            db.execute("SELECT owner FROM progress WHERE item='book1'").fetchone()["owner"],
            "robert",
        )
        self.assertEqual(
            db.execute("SELECT owner FROM bookmarks WHERE book='book1'").fetchone()["owner"],
            "robert",
        )
        self.assertEqual(
            db.execute("SELECT owner FROM libraries WHERE path=?", (str(bob_dir),)).fetchone()["owner"],
            "robert",
        )
        allowed = db.execute(
            "SELECT allowed_users FROM libraries WHERE name='SharedR'"
        ).fetchone()["allowed_users"]
        self.assertEqual(allowed, "robert,charlie")
        self.assertEqual(
            db.execute("SELECT scope FROM book_variants WHERE book='book1'").fetchone()["scope"],
            "user:robert",
        )
        new_vdir = variants._scope_dir("user:robert") / "book1" / "zh-hans" / "0001.webp"
        self.assertTrue(new_vdir.is_file())
        self.assertFalse(old_vdir.exists())

        # Admin resets robert's password (including another admin later)
        await self._api(
            "/admin", {"action": "reset", "name": "robert", "pw": "robert-new-pw"}
        )
        await self._api("/admin", {"action": "admin", "name": "robert"})

        # Admin changes self password via /admin reset while preserving saved NAS password & session
        self.app[ACCOUNTS_KEY].remember_connection(
            next(s for s in self.app[ACCOUNTS_KEY].logins.values() if s["name"] == "admin"),
            r"\\192.168.1.50\comics",
            "nasuser",
            "nas-secret",
            save=True,
        )
        await self._api(
            "/private-password", {"normal_pw": "test-password", "pw": "priv-secret-pw"}
        )
        # Reject collision with independent space password
        await self._api(
            "/admin",
            {"action": "reset", "name": "admin", "pw": "priv-secret-pw"},
            status=400,
        )
        # Valid self password change via /admin keeps session alive and preserves DEK
        self_reset = await self._api(
            "/admin", {"action": "reset", "name": "admin", "pw": "admin-new-pw"}
        )
        self.assertEqual(self_reset["self_name"], "admin")
        adm_sess = next(
            s for s in self.app[ACCOUNTS_KEY].logins.values() if s["name"] == "admin"
        )
        self.assertEqual(
            self.app[ACCOUNTS_KEY].get_saved_password(
                adm_sess, r"\\192.168.1.50\comics", "nasuser"
            ),
            "nas-secret",
        )

        # Anti-lockout: admin cannot self-delete, self-disable, or self-demote
        await self._api("/admin", {"action": "delete", "name": "admin"}, status=400)
        await self._api("/admin", {"action": "active", "name": "admin"}, status=400)
        await self._api("/admin", {"action": "admin", "name": "admin"}, status=400)

        # Admin renames self: admin -> chief
        self_ren = await self._api(
            "/admin", {"action": "rename", "name": "admin", "new_name": "chief"}
        )
        self.assertEqual(self_ren["self_name"], "chief")
        self.assertEqual(self_ren["renamed"], {"old": "admin", "new": "chief"})
        # Current session remains valid and authenticated as 'chief'
        me_after = await self._api("/me")
        self.assertEqual(me_after["name"], "chief")
        # ensure_admin() must NOT recreate a new 'admin' user
        self.assertTrue(self.app[ACCOUNTS_KEY].has_any_admin())
        self.assertIsNone(self.app[ACCOUNTS_KEY].get_user("admin"))
        self.assertIsNone(ensure_admin(self.app[CONFIG_KEY]))
        self.assertIsNone(self.app[ACCOUNTS_KEY].get_user("admin"))

        # Old admin password fails, new chief password works
        await self._api("/exit", {})
        await self._api("/signin", {"name": "chief", "pw": "test-password"}, status=403)
        chief_me = await self._api("/signin", {"name": "chief", "pw": "admin-new-pw"})
        self.assertEqual(chief_me["name"], "chief")

        # Chief can also reset the other admin (robert) password
        await self._api(
            "/admin", {"action": "reset", "name": "robert", "pw": "robert-final-pw"}
        )
        await self._api("/exit", {})
        await self._api("/signin", {"name": "robert", "pw": "robert-new-pw"}, status=403)
        rob_me = await self._api("/signin", {"name": "robert", "pw": "robert-final-pw"})
        self.assertEqual(rob_me["name"], "robert")

    async def test_download_folder_and_archive_as_cbz(self) -> None:
        from PIL import Image

        dl_dir = self.local_root / "dl_test"
        ch_dir = dl_dir / "folder_comic"
        ch_dir.mkdir(parents=True)
        for i in (1, 2):
            buf = io.BytesIO()
            Image.new("RGB", (40, 60), color=(i * 60, 100, 150)).save(buf, format="PNG")
            (ch_dir / f"{i:02d}.png").write_bytes(buf.getvalue())
        cbz_path = dl_dir / "pack_comic.cbz"
        with zipfile.ZipFile(cbz_path, "w") as zf:
            buf = io.BytesIO()
            Image.new("RGB", (40, 60), color=(20, 200, 80)).save(buf, format="PNG")
            zf.writestr("001.png", buf.getvalue())

        await self._api("/signin", {"name": "admin", "pw": "test-password"})
        await self._api("/connect", {"protocol": "local", "path": str(dl_dir)})
        books_res = {}
        for _ in range(50):
            books_res = await self._api("/books?start=0")
            if not books_res.get("busy"):
                break
            await asyncio.sleep(0.05)
        by_name = {b[1]: b[0] for b in books_res["items"]}
        self.assertIn("folder_comic", by_name)
        self.assertIn("pack_comic.cbz", by_name)

        # Folder comic is packed into a valid CBZ with Content-Length
        r_folder = await self.client.get(
            f"/download/book/{by_name['folder_comic']}", headers=self.headers
        )
        self.assertEqual(r_folder.status, 200)
        self.assertIn("comicbook+zip", r_folder.headers.get("Content-Type", ""))
        self.assertGreater(int(r_folder.headers.get("Content-Length", "0")), 0)
        body_folder = await r_folder.read()
        with zipfile.ZipFile(io.BytesIO(body_folder)) as zf:
            self.assertEqual(sorted(zf.namelist()), ["0001.png", "0002.png"])

        # Existing CBZ streams directly with ?format=cbz
        r_cbz = await self.client.get(
            f"/download/book/{by_name['pack_comic.cbz']}?format=cbz",
            headers=self.headers,
        )
        self.assertEqual(r_cbz.status, 200)
        body_cbz = await r_cbz.read()
        with zipfile.ZipFile(io.BytesIO(body_cbz)) as zf:
            self.assertEqual(zf.namelist(), ["001.png"])


if __name__ == "__main__":
    unittest.main()
