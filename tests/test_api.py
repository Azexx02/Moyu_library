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
from moyu.server import ACCOUNTS_KEY, TRANSLATOR_KEY, create_app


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
        self.assertTrue((await thumb_resp.read()).startswith(b"\xff\xd8"))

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

        # Configure translation API & mock Vision response
        cfg = await self._api(
            "/translate/config",
            {
                "engine": "vision_llm",
                "api_base": "https://api.example.com/v1",
                "api_key": "sk-test",
                "model": "gpt-4o-mini",
                "target_lang": "简体中文",
            },
        )
        self.assertTrue(cfg["enabled"])
        self.assertTrue(cfg["has_key"])

        fake_blocks = [
            {"x": 5.0, "y": 5.0, "w": 30.0, "h": 15.0, "orig": "テスト", "trans": "测试"}
        ]
        with mock.patch.object(
            self.app[TRANSLATOR_KEY], "_call_vision_api", return_value=fake_blocks
        ):
            tr = await self._api(f"/translate/{book_key}/1", {"force": False})
            self.assertEqual(tr["blocks"], fake_blocks)
            self.assertFalse(tr["cached"])
            tr2 = await self._api(f"/translate/{book_key}/1", {"force": False})
            self.assertTrue(tr2["cached"])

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
        # 1. Admin default home points to <local_root>/admin (not raw <local_root>)
        admin_home = self.local_root / "admin"
        admin_home.mkdir()
        (admin_home / "admin_only.txt").write_bytes(b"admin note")
        admin_info = await self._api("/signin", {"name": "admin", "pw": "test-password"})
        admin_home_entries = [x for x in admin_info["libraries"] if x["id"] == "env:admin-home"]
        self.assertEqual(len(admin_home_entries), 1)
        self.assertEqual(admin_home_entries[0]["name"], "我的书库")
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
        alice_home = self.local_root / "alice"
        self.assertTrue(alice_home.is_dir())
        (alice_home / "mine.txt").write_bytes(b"alice note")
        priv_dir = alice_home / "vault"
        priv_dir.mkdir()
        (priv_dir / "secret.txt").write_bytes(b"vault note")

        # 2. Normal login: one-click switching between 我的书库 and 公共漫画
        await self._api("/exit", {})
        info_norm = await self._api("/signin", {"name": "alice", "pw": "alice-normal"})
        self.assertFalse(info_norm["private_mode"])
        names = [x["name"] for x in info_norm["libraries"]]
        self.assertIn("我的书库", names)
        self.assertIn("公共漫画", names)
        home_id = next(x["id"] for x in info_norm["libraries"] if x["name"] == "我的书库")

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
        carol_home = next(x for x in carol_info["libraries"] if x["name"] == "我的书库")
        self.assertEqual(carol_home["path"], str(custom_carol.resolve()))

        # 9. Per-item private_items for both a comic and a novel inside a normal library
        import zipfile

        (shared_dir / "hidden_comic.cbz").write_bytes(b"")
        with zipfile.ZipFile(shared_dir / "hidden_comic.cbz", "w") as zf:
            zf.writestr("1.jpg", _sample_jpeg_bytes("blue"))
        (shared_dir / "hidden_novel.txt").write_bytes(b"secret novel text")

        # Connect normal alice to shared_comics and wait briefly for scan
        await self._api("/exit", {})
        await self._api("/signin", {"name": "alice", "pw": "alice-normal"})
        await self._api("/connect", {"library_id": shared_id})
        for _ in range(20):
            books_res = await self._api("/books?start=0")
            if not books_res["busy"]:
                break
            await asyncio.sleep(0.05)
        comic_key = next(b[0] for b in books_res["items"] if b[1] == "hidden_comic.cbz")
        novel_key = next(b[0] for b in books_res["items"] if b[1] == "hidden_novel.txt")

        # Normal session rejected with 403
        await self._api("/private-items", {"keys": [comic_key, novel_key], "private": True}, 403)

        # Private session marks both comic & novel private inside normal library
        await self._api("/exit", {})
        await self._api("/signin", {"name": "alice", "pw": "alice-secret"})
        await self._api("/connect", {"library_id": shared_id})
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
        await self._api("/connect", {"library_id": shared_id})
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
        await self._api("/connect", {"library_id": shared_id})
        unpm_res = await self._api(
            "/private-items", {"keys": [comic_key, novel_key], "private": False}
        )
        self.assertNotIn(comic_key, unpm_res["private_items"])
        self.assertNotIn(novel_key, unpm_res["private_items"])
        await self._api("/exit", {})
        await self._api("/signin", {"name": "alice", "pw": "alice-normal"})
        await self._api("/connect", {"library_id": shared_id})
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


if __name__ == "__main__":
    unittest.main()
