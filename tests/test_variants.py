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
                        "alice", lib, "bk1", "简体中文", use_lama=False, is_shared=True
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
                        "alice", lib, "bk1", "English", use_lama=False, is_private=True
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


if __name__ == "__main__":
    unittest.main()
