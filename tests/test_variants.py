"""Unit tests for typesetting, custom font validation, and multi-language baked variants."""

from __future__ import annotations

import asyncio
import io
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from PIL import Image

from moyu.config import Config
from moyu.db import Database
from moyu.translate import TranslationService
from moyu.typeset import (
    BUILTIN_FONT_NAME,
    find_cjk_font,
    is_vertical_block,
    list_available_fonts,
    render_translated_page,
    validate_font_bytes,
)
from moyu.variants import BookVariantService, lang_to_slug


def _page_bytes(color: tuple[int, int, int] = (230, 230, 230)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (400, 600), color).save(buf, "PNG")
    return buf.getvalue()


class _FakeLib:
    def __init__(self, key: str, pages: list[bytes]) -> None:
        self.pages = pages
        self.books = {
            key: SimpleNamespace(
                name="TestComic.cbz",
                files=[f"{i:03d}.png" for i in range(1, len(pages) + 1)],
            )
        }

    def read_page_bytes(self, _book, page: int) -> bytes:
        return self.pages[page - 1]


class TestTypesetAndFonts(unittest.TestCase):
    def test_font_validation_and_priority(self) -> None:
        fake_ttf = b"\x00\x01\x00\x00" + b"0" * 2048
        self.assertEqual(validate_font_bytes(fake_ttf, "../../My Font.ttf"), "My_Font.ttf")
        with self.assertRaises(ValueError):
            validate_font_bytes(fake_ttf, "bad.exe")
        with self.assertRaises(ValueError):
            validate_font_bytes(b"NOTAFONT" + b"0" * 2048, "bad.ttf")

        with tempfile.TemporaryDirectory() as u_tmp, tempfile.TemporaryDirectory() as b_tmp:
            user_dir = Path(u_tmp)
            builtin_dir = Path(b_tmp)
            builtin_font = builtin_dir / BUILTIN_FONT_NAME
            builtin_font.write_bytes(fake_ttf)

            # Built-in LXGW used when no user font exists
            self.assertEqual(
                Path(find_cjk_font("", user_fonts_dir=user_dir, builtin_fonts_dir=builtin_dir) or ""),
                builtin_font,
            )

            # User-uploaded font overrides built-in by default
            user_font = user_dir / "custom.ttf"
            user_font.write_bytes(fake_ttf)
            self.assertEqual(
                Path(find_cjk_font("", user_fonts_dir=user_dir, builtin_fonts_dir=builtin_dir) or ""),
                user_font,
            )
            # Explicit built-in preference still works
            self.assertEqual(
                Path(
                    find_cjk_font(
                        BUILTIN_FONT_NAME, user_fonts_dir=user_dir, builtin_fonts_dir=builtin_dir
                    )
                    or ""
                ),
                builtin_font,
            )
            fonts = list_available_fonts(user_dir, builtin_dir)
            self.assertEqual(len(fonts), 2)
            self.assertFalse(fonts[0]["builtin"])
            self.assertTrue(fonts[1]["builtin"])

    def test_adaptive_vertical_and_full_page_inpaint_render(self) -> None:
        self.assertTrue(is_vertical_block({"vertical": True, "trans": "早上好"}, 80, 200))
        self.assertFalse(is_vertical_block({"vertical": False, "trans": "早上好"}, 80, 200))
        self.assertFalse(is_vertical_block({"vertical": True, "trans": "Hello!"}, 80, 200))

        blocks = [
            {
                "x": 60.0,
                "y": 15.0,
                "w": 22.0,
                "h": 40.0,
                "orig": "おはよう",
                "trans": "早上好啊！",
                "in_bubble": True,
                "vertical": True,
                "bg": "#ffffff",
                "fg": "#111111",
            },
            {
                "x": 10.0,
                "y": 70.0,
                "w": 45.0,
                "h": 15.0,
                "orig": "Hey!",
                "trans": "喂！等等我",
                "in_bubble": False,
                "vertical": False,
                "bg": "",
                "fg": "#111111",
            },
        ]

        inpaint_calls = 0

        def fake_inpaint(im: Image.Image, mask: Image.Image) -> Image.Image:
            nonlocal inpaint_calls
            inpaint_calls += 1
            self.assertEqual(im.size, (400, 600))
            self.assertIsNotNone(mask.getbbox())
            return im

        out = render_translated_page(_page_bytes(), blocks, inpaint_fn=fake_inpaint)
        self.assertEqual(inpaint_calls, 1)  # single full-page call!
        self.assertTrue(out.startswith(b"RIFF") or out.startswith(b"\xff\xd8"))

        # Bubble-fill fallback without LaMa
        out_fb = render_translated_page(_page_bytes(), blocks, inpaint_fn=None)
        self.assertTrue(len(out_fb) > 100)


class TestBookVariantService(unittest.IsolatedAsyncioTestCase):
    async def test_scope_isolation_batch_worker_rebake_and_export(self) -> None:
        self.assertEqual(lang_to_slug("简体中文"), "zh-hans")
        self.assertEqual(lang_to_slug("English"), "en")
        self.assertTrue(lang_to_slug("Français").startswith("lang-"))

        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            db = Database(state)
            cfg = Config(state_dir=state)
            translator = TranslationService(db, cfg)
            translator.save_config(
                {
                    "ocr_engine": "onnx",
                    "mt_provider": "deeplx",
                    "mt_base": "http://127.0.0.1:1188/translate",
                    "target_lang": "简体中文",
                }
            )
            svc = BookVariantService(db, translator, state)
            lib = _FakeLib("bk1", [_page_bytes(), _page_bytes((200, 220, 240))])

            fake_blocks = [
                {
                    "x": 20.0,
                    "y": 20.0,
                    "w": 30.0,
                    "h": 20.0,
                    "orig": "hi",
                    "trans": "嗨",
                    "in_bubble": True,
                    "bg": "#ffffff",
                    "fg": "#111111",
                    "vertical": False,
                }
            ]
            try:
                with mock.patch.object(
                    translator,
                    "translate_image_to_blocks",
                    return_value=(fake_blocks, translator.get_effective_config(), "简体中文"),
                ):
                    # 1. Start shared public-library job as alice
                    job = svc.start_job(
                        "alice", lib, "bk1", "简体中文", render_mode="lama", use_lama=False, is_shared=True
                    )
                    self.assertEqual(job["status"], "queued")
                    # Wait for worker to finish both pages
                    for _ in range(40):
                        cur = svc.list_book_variants("alice", "bk1", private_mode=False, is_shared=True)
                        if cur and cur[0]["status"] == "done":
                            break
                        await asyncio.sleep(0.05)

                    # Visible to bob in Normal Space because it's a shared library
                    bob_vars = svc.list_visible_variants(
                        "bob", ["bk1"], private_mode=False, shared_keys={"bk1"}
                    )
                    self.assertEqual(len(bob_vars["bk1"]), 1)
                    self.assertEqual(bob_vars["bk1"][0]["done_pages"], 2)

                    hit = svc.read_variant_page(
                        "bob", "bk1", 1, "简体中文", private_mode=False, is_shared=True
                    )
                    self.assertIsNotNone(hit)
                    self.assertFalse(hit[1])

                    # 2. Private variant for alice is completely hidden in Normal Space
                    priv_job = svc.start_job(
                        "alice", lib, "bk1", "English", render_mode="lama", use_lama=False, is_private=True
                    )
                    self.assertTrue(priv_job["is_private"])
                    for _ in range(40):
                        cur = svc.list_book_variants("alice", "bk1", private_mode=True, is_shared=True)
                        if any(v["lang"] == "English" and v["status"] == "done" for v in cur):
                            break
                        await asyncio.sleep(0.05)

                    normal_vars = svc.list_book_variants(
                        "alice", "bk1", private_mode=False, is_shared=True
                    )
                    self.assertEqual([v["lang"] for v in normal_vars], ["简体中文"])
                    self.assertIsNone(
                        svc.read_variant_page(
                            "alice", "bk1", 1, "English", private_mode=False, is_shared=True
                        )
                    )
                    priv_hit = svc.read_variant_page(
                        "alice", "bk1", 1, "English", private_mode=True, is_shared=True
                    )
                    self.assertIsNotNone(priv_hit)
                    self.assertTrue(priv_hit[1])

                    # 3. Single-page rebake
                    rb = await svc.rebake_page(
                        "alice",
                        lib,
                        "bk1",
                        1,
                        "简体中文",
                        private_mode=False,
                        is_shared=True,
                        blocks=fake_blocks,
                    )
                    self.assertTrue(rb["ok"])

                    # 4. CBZ export
                    cbz_path = svc.build_export_cbz(
                        "alice", lib, "bk1", "简体中文", private_mode=False, is_shared=True
                    )
                    try:
                        with zipfile.ZipFile(cbz_path) as zf:
                            self.assertEqual(sorted(zf.namelist()), ["0001.webp", "0002.webp"])
                    finally:
                        cbz_path.unlink(missing_ok=True)

                    # 5. Delete variant
                    self.assertTrue(
                        svc.delete_variant(
                            "alice", "bk1", "English", private_mode=True, is_shared=True
                        )
                    )
                    after_del = svc.list_book_variants(
                        "alice", "bk1", private_mode=True, is_shared=True
                    )
                    self.assertEqual([v["lang"] for v in after_del], ["简体中文"])
            finally:
                await svc.close()
                await translator.close()
                db.close()

    async def test_shared_cache_reuse_bubble_to_lama_upgrade_and_edit_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            db = Database(state)
            cfg = Config(state_dir=state)
            translator = TranslationService(db, cfg)
            translator.save_config(
                {
                    "ocr_engine": "onnx",
                    "mt_provider": "deeplx",
                    "mt_base": "http://127.0.0.1:1188/translate",
                    "target_lang": "简体中文",
                }
            )
            svc = BookVariantService(db, translator, state)
            lib = _FakeLib("bk2", [_page_bytes(), _page_bytes((200, 220, 240))])

            page1_rt = [
                {
                    "x": 15.0,
                    "y": 15.0,
                    "w": 30.0,
                    "h": 20.0,
                    "orig": "おはよう",
                    "trans": "早啊（实时校对版）",
                    "in_bubble": True,
                    "bg": "#ffffff",
                    "fg": "#111111",
                    "vertical": False,
                }
            ]
            page2_new = [
                {
                    "x": 15.0,
                    "y": 40.0,
                    "w": 30.0,
                    "h": 20.0,
                    "orig": "じゃあね",
                    "trans": "拜拜",
                    "in_bubble": True,
                    "bg": "#ffffff",
                    "fg": "#111111",
                    "vertical": False,
                }
            ]
            try:
                # Pre-populate shared real-time cache for page 1
                translator.save_shared_blocks("bk2", 1, "简体中文", page1_rt)

                calls = 0

                async def fake_translate(_raw: bytes, target_lang: str | None = None):
                    nonlocal calls
                    calls += 1
                    return page2_new, translator.get_effective_config(), target_lang or "简体中文"

                with mock.patch.object(translator, "translate_image_to_blocks", side_effect=fake_translate):
                    # 1. Start bubble batch job -> page 1 MUST reuse real-time cache (0 calls), only page 2 runs OCR+MT
                    job = svc.start_job("alice", lib, "bk2", "简体中文", render_mode="bubble")
                    self.assertEqual(job["render_mode"], "bubble")
                    for _ in range(40):
                        cur = svc.list_book_variants("alice", "bk2", private_mode=False, is_shared=False)
                        if cur and cur[0]["status"] == "done":
                            break
                        await asyncio.sleep(0.05)

                    self.assertEqual(calls, 1)  # page 1 reused from real-time cache!
                    p1_blocks, rmode = svc.get_page_blocks(
                        "alice", "bk2", 1, "简体中文", private_mode=False, is_shared=False
                    )
                    self.assertEqual(rmode, "bubble")
                    self.assertEqual(p1_blocks[0]["trans"], "早啊（实时校对版）")
                    # Page 2 written back to shared real-time cache
                    self.assertEqual(
                        translator.get_shared_cached_blocks("bk2", 2, "简体中文")[0]["trans"],
                        "拜拜",
                    )

                    # 1b. Entering comic normally and clicking translate hits the pre-translated cache directly
                    res_rt = await translator.translate_page(
                        lib.read_page_bytes(lib.books["bk2"], 2), "bk2", 2
                    )
                    self.assertTrue(res_rt["cached"])
                    self.assertEqual(res_rt["blocks"][0]["trans"], "拜拜")
                    self.assertEqual(calls, 1)

                    # 1c. Proofreading page 1 in normal reader cache flows into subsequent LaMa upgrade
                    edited_p1 = [{**page1_rt[0], "trans": "早呀（阅读器校对）"}]
                    translator.save_shared_blocks("bk2", 1, "简体中文", edited_p1)

                    # 2. Upgrade bubble -> lama -> ZERO extra OCR/MT calls and picks up proofread cache!
                    up = svc.start_job("alice", lib, "bk2", "简体中文", render_mode="lama", use_lama=False)
                    self.assertEqual(up["render_mode"], "lama")
                    self.assertEqual(up["done_pages"], 0)  # no webp yet
                    for _ in range(40):
                        cur = svc.list_book_variants("alice", "bk2", private_mode=False, is_shared=False)
                        if cur and cur[0]["status"] == "done":
                            break
                        await asyncio.sleep(0.05)

                    self.assertEqual(calls, 1)  # still 1 — zero duplicate OCR/MT calls!
                    self.assertIsNotNone(
                        svc.read_variant_page(
                            "alice", "bk2", 1, "简体中文", private_mode=False, is_shared=False
                        )
                    )
                    upgraded_p1, upgraded_mode = svc.get_page_blocks(
                        "alice", "bk2", 1, "简体中文", private_mode=False, is_shared=False
                    )
                    self.assertEqual(upgraded_mode, "lama")
                    self.assertEqual(upgraded_p1[0]["trans"], "早呀（阅读器校对）")

                    # 3. Editing blocks via rebake_page syncs shared cache without re-running OCR/MT
                    edited = [{**page1_rt[0], "trans": "早呀（二次校对）"}]
                    await svc.rebake_page(
                        "alice",
                        lib,
                        "bk2",
                        1,
                        "简体中文",
                        private_mode=False,
                        is_shared=False,
                        blocks=edited,
                    )
                    self.assertEqual(calls, 1)
                    self.assertEqual(
                        translator.get_shared_cached_blocks("bk2", 1, "简体中文")[0]["trans"],
                        "早呀（二次校对）",
                    )
                    # 4. Manual edit -> whole-book background rebuild (rebuild=True) with ZERO extra OCR/MT calls
                    re_edited = [{**page1_rt[0], "trans": "早呀（整本重嵌）"}]
                    translator.save_shared_blocks("bk2", 1, "简体中文", re_edited)
                    rebuilt = svc.start_job(
                        "alice", lib, "bk2", "简体中文", render_mode="lama", use_lama=False, rebuild=True
                    )
                    self.assertEqual(rebuilt["done_pages"], 0)
                    for _ in range(40):
                        cur = svc.list_book_variants("alice", "bk2", private_mode=False, is_shared=False)
                        if cur and cur[0]["status"] == "done":
                            break
                        await asyncio.sleep(0.05)

                    self.assertEqual(calls, 1)  # still 1 — reused edited shared cache!
                    rb_blocks, _ = svc.get_page_blocks(
                        "alice", "bk2", 1, "简体中文", private_mode=False, is_shared=False
                    )
                    self.assertEqual(rb_blocks[0]["trans"], "早呀（整本重嵌）")
                    out_cbz = svc.build_export_cbz(
                        "alice", lib, "bk2", "简体中文", private_mode=False, is_shared=False
                    )
                    try:
                        with zipfile.ZipFile(out_cbz, "r") as zf:
                            self.assertEqual(sorted(zf.namelist()), ["0001.webp", "0002.webp"])
                    finally:
                        out_cbz.unlink(missing_ok=True)
            finally:
                await svc.close()
                await translator.close()
                db.close()

    async def test_uploaded_variant_diff_page_count_export_and_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            db = Database(state)
            cfg = Config(state_dir=state)
            translator = TranslationService(db, cfg)
            svc = BookVariantService(db, translator, state)
            lib = _FakeLib("bk3", [_page_bytes(), _page_bytes((210, 210, 210))])

            # Build a 3-page CBZ mixing PNG and JPEG
            jpg_buf = io.BytesIO()
            Image.new("RGB", (320, 480), (180, 200, 220)).save(jpg_buf, "JPEG")
            up_cbz = state / "ja_edition.cbz"
            with zipfile.ZipFile(up_cbz, "w") as zf:
                zf.writestr("page_1.png", _page_bytes((255, 240, 240)))
                zf.writestr("page_2.png", _page_bytes((240, 255, 240)))
                zf.writestr("page_10.jpg", jpg_buf.getvalue())

            try:
                var = svc.save_uploaded_variant(
                    "alice", lib, "bk3", "日本語", "ja_edition.cbz", up_cbz, is_shared=True
                )
                self.assertEqual(var["render_mode"], "uploaded")
                self.assertEqual(var["status"], "done")
                self.assertEqual(var["total_pages"], 3)
                self.assertEqual(var["done_pages"], 3)

                p3 = svc.read_variant_page(
                    "bob", "bk3", 3, "日本語", private_mode=False, is_shared=True
                )
                self.assertIsNotNone(p3)
                self.assertFalse(p3[1])
                self.assertEqual(p3[2], "jpeg")

                p1 = svc.read_variant_page(
                    "bob", "bk3", 1, "日本語", private_mode=False, is_shared=True
                )
                self.assertIsNotNone(p1)
                self.assertEqual(p1[2], "png")

                with self.assertRaises(ValueError):
                    await svc.rebake_page(
                        "alice", lib, "bk3", 1, "日本語", private_mode=False, is_shared=True
                    )

                out_cbz = svc.build_export_cbz(
                    "bob", lib, "bk3", "日本語", private_mode=False, is_shared=True
                )
                try:
                    with zipfile.ZipFile(out_cbz, "r") as zf:
                        self.assertEqual(sorted(zf.namelist()), ["0001.png", "0002.png", "0003.jpg"])
                finally:
                    out_cbz.unlink(missing_ok=True)

                # Space isolation for uploaded private edition
                priv_var = svc.save_uploaded_variant(
                    "alice", lib, "bk3", "English", "en.cbz", up_cbz, is_private=True
                )
                self.assertTrue(priv_var["is_private"])
                self.assertEqual(
                    [v["lang"] for v in svc.list_book_variants("alice", "bk3", private_mode=False, is_shared=True)],
                    ["日本語"],
                )
                self.assertEqual(
                    sorted(v["lang"] for v in svc.list_book_variants("alice", "bk3", private_mode=True, is_shared=True)),
                    ["English", "日本語"],
                )
                self.assertIsNone(
                    svc.read_variant_page("alice", "bk3", 1, "English", private_mode=False, is_shared=True)
                )
                self.assertIsNotNone(
                    svc.read_variant_page("alice", "bk3", 1, "English", private_mode=True, is_shared=True)
                )
            finally:
                await svc.close()
                await translator.close()
                db.close()

    async def test_rebuild_modes_changed_retranslate_and_retranslate_bake(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            db = Database(state)
            cfg = Config(state_dir=state)
            translator = TranslationService(db, cfg)
            translator.save_config(
                {
                    "ocr_engine": "onnx",
                    "mt_provider": "deeplx",
                    "mt_base": "http://127.0.0.1:1188/translate",
                    "target_lang": "简体中文",
                }
            )
            svc = BookVariantService(db, translator, state)
            p1_bytes = _page_bytes((255, 250, 240))
            p2_bytes = _page_bytes((240, 250, 255))
            lib = _FakeLib("bk4", [p1_bytes, p2_bytes])

            trans_calls = 0
            render_calls = 0
            gen = 1

            async def fake_translate(raw: bytes, target_lang: str | None = None):
                nonlocal trans_calls
                trans_calls += 1
                idx = 1 if raw == p1_bytes else 2
                return (
                    [
                        {
                            "x": 15.0,
                            "y": 15.0,
                            "w": 30.0,
                            "h": 20.0,
                            "orig": f"orig-{idx}",
                            "trans": f"译文-g{gen}-p{idx}",
                            "in_bubble": True,
                            "bg": "#ffffff",
                            "fg": "#111111",
                            "vertical": False,
                        }
                    ],
                    translator.get_effective_config(),
                    target_lang or "简体中文",
                )

            real_render = __import__("moyu.variants", fromlist=["render_translated_page"]).render_translated_page

            def spy_render(*args, **kwargs):
                nonlocal render_calls
                render_calls += 1
                return real_render(*args, **kwargs)

            async def wait_done() -> dict:
                for _ in range(50):
                    cur = svc.list_book_variants("alice", "bk4", private_mode=False, is_shared=False)
                    if cur and cur[0]["status"] == "done":
                        return cur[0]
                    await asyncio.sleep(0.05)
                self.fail("Job did not finish in time")

            try:
                with (
                    mock.patch.object(translator, "translate_image_to_blocks", side_effect=fake_translate),
                    mock.patch("moyu.variants.render_translated_page", side_effect=spy_render),
                ):
                    # 1. Initial bake -> 2 translate calls, 2 render calls
                    svc.start_job("alice", lib, "bk4", "简体中文", render_mode="lama", use_lama=False)
                    await wait_done()
                    self.assertEqual(trans_calls, 2)
                    self.assertEqual(render_calls, 2)

                    # 2. rebuild_mode='changed' with no edits -> 0 changed, 0 extra calls
                    res_none = svc.start_job(
                        "alice", lib, "bk4", "简体中文", render_mode="lama", use_lama=False, rebuild_mode="changed"
                    )
                    self.assertEqual(res_none["changed_pages"], 0)
                    self.assertEqual(res_none["status"], "done")
                    self.assertEqual(trans_calls, 2)
                    self.assertEqual(render_calls, 2)

                    # 3. Edit ONLY page 1 -> rebuild_mode='changed' renders ONLY page 1, 0 OCR/MT calls
                    p1_cached = translator.get_shared_cached_blocks("bk4", 1, "简体中文")
                    translator.save_shared_blocks(
                        "bk4", 1, "简体中文", [{**p1_cached[0], "trans": "手动校对-p1"}]
                    )
                    res_one = svc.start_job(
                        "alice", lib, "bk4", "简体中文", render_mode="lama", use_lama=False, rebuild_mode="changed"
                    )
                    self.assertEqual(res_one["changed_pages"], 1)
                    await wait_done()
                    self.assertEqual(trans_calls, 2)
                    self.assertEqual(render_calls, 3)
                    b1, _ = svc.get_page_blocks("alice", "bk4", 1, "简体中文", private_mode=False, is_shared=False)
                    self.assertEqual(b1[0]["trans"], "手动校对-p1")

                    # 4. rebuild_mode='retranslate' -> 2 new OCR/MT calls, 0 renders, existing baked json stays
                    gen = 2
                    svc.start_job(
                        "alice", lib, "bk4", "简体中文", render_mode="lama", use_lama=False, rebuild_mode="retranslate"
                    )
                    await wait_done()
                    self.assertEqual(trans_calls, 4)
                    self.assertEqual(render_calls, 3)
                    self.assertEqual(
                        translator.get_shared_cached_blocks("bk4", 1, "简体中文")[0]["trans"], "译文-g2-p1"
                    )
                    self.assertEqual(
                        translator.get_shared_cached_blocks("bk4", 2, "简体中文")[0]["trans"], "译文-g2-p2"
                    )
                    b1_still_old, _ = svc.get_page_blocks(
                        "alice", "bk4", 1, "简体中文", private_mode=False, is_shared=False
                    )
                    self.assertEqual(b1_still_old[0]["trans"], "手动校对-p1")

                    # Now 'changed' detects BOTH pages differ and re-bakes both with 0 extra OCR/MT calls
                    res_two = svc.start_job(
                        "alice", lib, "bk4", "简体中文", render_mode="lama", use_lama=False, rebuild_mode="changed"
                    )
                    self.assertEqual(res_two["changed_pages"], 2)
                    await wait_done()
                    self.assertEqual(trans_calls, 4)
                    self.assertEqual(render_calls, 5)
                    b1_v2, _ = svc.get_page_blocks("alice", "bk4", 1, "简体中文", private_mode=False, is_shared=False)
                    self.assertEqual(b1_v2[0]["trans"], "译文-g2-p1")

                    # 5. rebuild_mode='retranslate_bake' -> 2 new OCR/MT calls + 2 renders
                    gen = 3
                    svc.start_job(
                        "alice",
                        lib,
                        "bk4",
                        "简体中文",
                        render_mode="lama",
                        use_lama=False,
                        rebuild_mode="retranslate_bake",
                    )
                    await wait_done()
                    self.assertEqual(trans_calls, 6)
                    self.assertEqual(render_calls, 7)
                    b2_v3, _ = svc.get_page_blocks("alice", "bk4", 2, "简体中文", private_mode=False, is_shared=False)
                    self.assertEqual(b2_v3[0]["trans"], "译文-g3-p2")
            finally:
                await svc.close()
                await translator.close()
                db.close()


if __name__ == "__main__":
    unittest.main()
