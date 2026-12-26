"""Unit tests for multi-engine comic translation: OCR+MT, manga-image-translator, and Vision LLM."""

from __future__ import annotations

import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

from moyu.config import Config
from moyu.db import Database
from moyu.translate import (
    TranslationService,
    map_target_lang,
    parse_tesseract_tsv,
    parse_translation_blocks,
    prepare_image_for_vision,
)


def _sample_png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (2000, 1000), "white").save(buf, "PNG")
    return buf.getvalue()


class TestTranslation(unittest.IsolatedAsyncioTestCase):
    def test_parse_tesseract_tsv(self) -> None:
        tsv = "\n".join(
            [
                "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext",
                "5\t1\t1\t1\t1\t1\t100\t200\t50\t40\t90.5\tお",
                "5\t1\t1\t1\t1\t2\t155\t200\t50\t40\t88.0\tはよう",
                "5\t1\t2\t1\t1\t1\t500\t500\t80\t30\t95.0\tHello",
                "5\t1\t2\t1\t1\t2\t590\t500\t80\t30\t92.0\tWorld",
                "5\t1\t3\t1\t1\t1\t10\t10\t20\t20\t10.0\tnoise",
            ]
        )
        regions = parse_tesseract_tsv(tsv, img_w=1000, img_h=1000)
        self.assertEqual(len(regions), 2)
        self.assertEqual(regions[0]["orig"], "おはよう")
        self.assertEqual(regions[0]["x"], 10.0)
        self.assertEqual(regions[0]["y"], 20.0)
        self.assertEqual(regions[1]["orig"], "Hello World")

    def test_distant_same_block_does_not_fuse_and_filters_noise(self) -> None:
        tsv = "\n".join(
            [
                "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext",
                # Same block_num=1, par_num=1, but far apart on page
                "5\t1\t1\t1\t1\t1\t50\t80\t40\t35\t90.0\tこんにちは",
                "5\t1\t1\t1\t2\t1\t700\t750\t40\t35\t90.0\tさようなら",
                # Giant border false positive (>45% width)
                "5\t1\t2\t1\t1\t1\t10\t10\t700\t600\t95.0\tBORDER",
                # Pure symbol noise
                "5\t1\t3\t1\t1\t1\t300\t300\t20\t20\t99.0\t!!!",
            ]
        )
        regions = parse_tesseract_tsv(tsv, img_w=1000, img_h=1000)
        self.assertEqual(len(regions), 2)
        self.assertEqual([r["orig"] for r in regions], ["こんにちは", "さようなら"])
        for r in regions:
            self.assertLessEqual(r["w"], 44.0)
            self.assertLessEqual(r["h"], 46.0)

    def test_vertical_cjk_reading_order_rtl(self) -> None:
        tsv = "\n".join(
            [
                "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext",
                # Right column (read first): 上 -> 下
                "5\t1\t1\t1\t1\t1\t200\t100\t28\t30\t92.0\tあ",
                "5\t1\t1\t1\t2\t1\t200\t136\t28\t30\t92.0\tい",
                # Left column (read second): 上 -> 下
                "5\t1\t1\t1\t3\t1\t160\t100\t28\t30\t92.0\tう",
                "5\t1\t1\t1\t4\t1\t160\t136\t28\t30\t92.0\tえ",
            ]
        )
        regions = parse_tesseract_tsv(tsv, img_w=1000, img_h=1000)
        self.assertEqual(len(regions), 1)
        self.assertEqual(regions[0]["orig"], "あいうえ")

    def test_run_local_ocr_uses_psm_11(self) -> None:
        from moyu.translate import run_local_ocr

        calls: list[tuple[list[str], dict[str, str] | None]] = []

        def fake_run(cmd, **kwargs):
            calls.append((cmd, kwargs.get("env")))
            return mock.Mock(
                returncode=0,
                stdout="level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n",
                stderr="",
            )

        with (
            mock.patch("moyu.translate.shutil.which", return_value="/usr/bin/tesseract"),
            mock.patch("moyu.translate.subprocess.run", side_effect=fake_run),
        ):
            run_local_ocr(_sample_png(), "jpn+jpn_vert+eng")

        # Single fast full-page pass with OMP_THREAD_LIMIT=1
        self.assertEqual(len(calls), 1)
        cmd, env = calls[0]
        self.assertIn("--psm", cmd)
        self.assertEqual(cmd[cmd.index("--psm") + 1], "11")
        self.assertIn("--oem", cmd)
        self.assertEqual(cmd[cmd.index("--oem") + 1], "1")
        self.assertIsNotNone(env)
        self.assertEqual(env["OMP_THREAD_LIMIT"], "1")

    def _synthetic_manga_page_with_vertical_bubble(self) -> bytes:
        from PIL import ImageDraw

        im = Image.new("RGB", (600, 800), (140, 140, 140))
        draw = ImageDraw.Draw(im)
        # Black-bordered vertical oval speech bubble (approx 110x240)
        draw.ellipse((350, 120, 460, 360), fill=(252, 250, 244), outline=(15, 15, 15), width=5)
        # Simulated dark vertical text strokes inside the bubble
        for yy in range(165, 315, 16):
            draw.rectangle((394, yy, 416, yy + 9), fill=(20, 20, 20))
        # Outer white border stripe (should be ignored by border flood-fill)
        draw.rectangle((0, 0, 599, 25), fill=(255, 255, 255))
        buf = io.BytesIO()
        im.save(buf, "PNG")
        return buf.getvalue()

    def test_detect_speech_bubbles_finds_enclosed_white_bubble_with_text(self) -> None:
        from moyu.translate import detect_speech_bubbles

        im = Image.open(io.BytesIO(self._synthetic_manga_page_with_vertical_bubble())).convert("RGB")
        bubbles = detect_speech_bubbles(im)
        self.assertEqual(len(bubbles), 1)
        b = bubbles[0]
        self.assertTrue(b["vertical"])
        self.assertTrue(b["bg"].startswith("#"))
        # Sampled background should be bright/near-white
        r = int(b["bg"][1:3], 16)
        self.assertGreater(r, 230)
        self.assertGreater(b["x"], 50.0)
        self.assertLess(b["y"], 25.0)

    def test_detect_speech_bubbles_handles_spiky_and_rejects_empty(self) -> None:
        import math
        from PIL import ImageDraw
        from moyu.translate import detect_speech_bubbles

        im = Image.new("RGB", (600, 800), (120, 120, 120))
        draw = ImageDraw.Draw(im)
        # 1. Spiky/starburst shout bubble with dark text strokes inside
        cx, cy = 200, 260
        pts = []
        for i in range(28):
            ang = i * (2.0 * math.pi / 28.0)
            rad = 135 if i % 2 == 0 else 75
            pts.append((cx + rad * math.cos(ang), cy + rad * math.sin(ang)))
        draw.polygon(pts, fill=(252, 252, 248), outline=(15, 15, 15), width=4)
        for yy in range(215, 305, 18):
            draw.rectangle((178, yy, 222, yy + 10), fill=(20, 20, 20))
        # 2. Empty white bubble with NO text inside (must be rejected)
        draw.ellipse((380, 480, 520, 680), fill=(255, 255, 255), outline=(15, 15, 15), width=5)

        bubbles = detect_speech_bubbles(im)
        self.assertEqual(len(bubbles), 1)
        self.assertLess(bubbles[0]["x"], 45.0)

    def test_garbage_ocr_filter_rejects_artwork_noise(self) -> None:
        from moyu.translate import _is_garbage_ocr_text

        self.assertTrue(_is_garbage_ocr_text("!!!...", 95.0, in_bubble=False))
        self.assertTrue(_is_garbage_ocr_text("|||///", 90.0, in_bubble=True))
        self.assertTrue(_is_garbage_ocr_text("一", 65.0, in_bubble=False))
        self.assertTrue(_is_garbage_ocr_text("ノ", 60.0, in_bubble=True))
        self.assertTrue(_is_garbage_ocr_text("Hello", 40.0, in_bubble=False))
        self.assertFalse(_is_garbage_ocr_text("おはよう", 78.0, in_bubble=True))
        self.assertFalse(_is_garbage_ocr_text("Hello world", 82.0, in_bubble=False))

    def test_run_local_ocr_bubble_first_uses_psm_5_and_marks_in_bubble(self) -> None:
        from moyu.translate import run_local_ocr

        calls: list[list[str]] = []

        def fake_run(cmd, **_kwargs):
            calls.append(cmd)
            psm = cmd[cmd.index("--psm") + 1]
            if psm == "5":
                return mock.Mock(
                    returncode=0,
                    stdout=(
                        "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
                        "5\t1\t1\t1\t1\t1\t40\t40\t30\t30\t92.0\t早\n"
                        "5\t1\t1\t1\t2\t1\t40\t76\t30\t30\t92.0\t安\n"
                    ),
                    stderr="",
                )
            return mock.Mock(
                returncode=0,
                stdout="level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n",
                stderr="",
            )

        with (
            mock.patch("moyu.translate.shutil.which", return_value="/usr/bin/tesseract"),
            mock.patch("moyu.translate.subprocess.run", side_effect=fake_run),
        ):
            blocks = run_local_ocr(
                self._synthetic_manga_page_with_vertical_bubble(), "jpn+jpn_vert+eng"
            )

        psms = [c[c.index("--psm") + 1] for c in calls]
        self.assertIn("5", psms)
        self.assertEqual(len(blocks), 1)
        self.assertTrue(blocks[0]["in_bubble"])
        self.assertTrue(blocks[0]["vertical"])
        self.assertEqual(blocks[0]["orig"], "早安")

    def test_map_target_lang(self) -> None:
        self.assertEqual(map_target_lang("简体中文", "deepl"), "ZH-HANS")
        self.assertEqual(map_target_lang("繁体中文", "deeplx"), "ZH-HANT")
        self.assertEqual(map_target_lang("简体中文", "baidu"), "zh")
        self.assertEqual(map_target_lang("简体中文", "google"), "zh-CN")
        self.assertEqual(map_target_lang("简体中文", "libretranslate"), "zh")
        self.assertEqual(map_target_lang("简体中文", "manga_translator"), "CHS")
        self.assertEqual(map_target_lang("日本語", "baidu"), "jp")

    def test_parse_translation_blocks_formats(self) -> None:
        raw = """```json
        [
          {"bbox": [100, 200, 500, 400], "orig": "おはよう", "trans": "早上好"},
          {"x": 10, "y": 50, "w": 30, "h": 20, "orig": "Hello", "trans": "你好"}
        ]
        ```"""
        blocks = parse_translation_blocks(raw)
        self.assertEqual(len(blocks), 2)
        self.assertEqual(blocks[0]["trans"], "早上好")
        self.assertEqual(blocks[1]["trans"], "你好")

    def test_parse_invalid_json_returns_empty(self) -> None:
        self.assertEqual(parse_translation_blocks("not json at all"), [])

    def test_prepare_image_resizes(self) -> None:
        b64, mime = prepare_image_for_vision(_sample_png(), max_dim=800)
        self.assertEqual(mime, "image/jpeg")
        self.assertTrue(len(b64) > 100)

    async def test_ocr_mt_pipeline_and_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp))
            try:
                svc = TranslationService(db, Config())
                saved = svc.save_config(
                    {
                        "engine": "ocr_mt",
                        "mt_provider": "deeplx",
                        "mt_base": "http://127.0.0.1:1188/translate",
                        "target_lang": "简体中文",
                    }
                )
                self.assertTrue(saved["enabled"])
                self.assertEqual(saved["engine"], "ocr_mt")

                fake_regions = [
                    {"x": 10.0, "y": 20.0, "w": 30.0, "h": 15.0, "orig": "おはよう", "trans": ""}
                ]
                with (
                    mock.patch("moyu.translate.run_local_ocr", return_value=fake_regions) as mock_ocr,
                    mock.patch.object(svc, "_translate_texts_mt", return_value=["早上好"]) as mock_mt,
                ):
                    res1 = await svc.translate_page(_sample_png(), "book1", 1)
                    self.assertFalse(res1["cached"])
                    self.assertEqual(res1["mode"], "blocks")
                    self.assertEqual(res1["blocks"][0]["trans"], "早上好")
                    mock_ocr.assert_called_once()
                    mock_mt.assert_called_once()

                    res2 = await svc.translate_page(_sample_png(), "book1", 1)
                    self.assertTrue(res2["cached"])
                    mock_ocr.assert_called_once()
            finally:
                db.close()

    async def test_manga_translator_image_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp))
            try:
                svc = TranslationService(db, Config())
                svc.save_config(
                    {
                        "engine": "manga_translator",
                        "manga_base": "http://127.0.0.1:5003",
                        "target_lang": "简体中文",
                    }
                )
                fake_resp = {
                    "mode": "image",
                    "image": "data:image/png;base64,iVBORw0KGgo=",
                    "blocks": [],
                }
                with mock.patch.object(svc, "_call_manga_translator", return_value=fake_resp) as m:
                    res = await svc.translate_page(_sample_png(), "book2", 1)
                    self.assertEqual(res["mode"], "image")
                    self.assertTrue(res["image"].startswith("data:image/png;base64,"))
                    self.assertFalse(res["cached"])
                    res2 = await svc.translate_page(_sample_png(), "book2", 1)
                    self.assertTrue(res2["cached"])
                    m.assert_called_once()
            finally:
                db.close()

    async def test_vision_llm_fallback_and_key_clear(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp))
            try:
                svc = TranslationService(db, Config())
                saved = svc.save_config(
                    {
                        "engine": "vision_llm",
                        "api_base": "https://api.example.com/v1",
                        "api_key": "sk-secret",
                        "model": "gpt-4o-mini",
                        "target_lang": "简体中文",
                    }
                )
                self.assertTrue(saved["enabled"])
                self.assertTrue(saved["has_llm_key"])
                self.assertNotIn("sk-secret", str(saved))

                fake_blocks = [
                    {"x": 10.0, "y": 10.0, "w": 20.0, "h": 10.0, "orig": "Hi", "trans": "嗨"}
                ]
                with mock.patch.object(svc, "_call_vision_api", return_value=fake_blocks) as mocked:
                    res1 = await svc.translate_page(_sample_png(), "book3", 1)
                    self.assertFalse(res1["cached"])
                    self.assertEqual(res1["blocks"], fake_blocks)
                    mocked.assert_called_once()

                cleared = svc.save_config({"clear_llm_key": True})
                self.assertFalse(cleared["has_llm_key"])
                self.assertFalse(cleared["enabled"])
            finally:
                db.close()

    def test_clear_key_overrides_env_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp))
            try:
                env_cfg = Config(
                    translate_engine="vision_llm",
                    translate_api_base="https://api.example.com/v1",
                    translate_api_key="env-llm-key",
                    translate_mt_provider="deepl",
                    translate_mt_key="env-mt-key",
                )
                svc = TranslationService(db, env_cfg)
                initial = svc.get_public_config(is_admin=True)
                self.assertTrue(initial["has_llm_key"])
                self.assertTrue(initial["has_mt_key"])

                cleared = svc.save_config({"clear_llm_key": True, "clear_mt_key": True})
                self.assertFalse(cleared["has_llm_key"])
                self.assertFalse(cleared["has_mt_key"])
                self.assertFalse(cleared["enabled"])
            finally:
                db.close()

    async def test_deeplx_batches_multiple_bubbles_into_single_request(self) -> None:
        import asyncio
        from aiohttp import web
        from aiohttp.test_utils import TestServer

        received: list[str] = []

        async def handle_deeplx(request: web.Request) -> web.Response:
            body = await request.json()
            text = body["text"]
            received.append(text)
            lines = text.split("\n")
            return web.json_response(
                {"code": 200, "data": "\n".join(f"ZH:{ln}" for ln in lines)}
            )

        app = web.Application()
        app.router.add_post("/translate", handle_deeplx)
        with tempfile.TemporaryDirectory() as tmp:
            async with TestServer(app) as server:
                db = Database(Path(tmp))
                try:
                    svc = TranslationService(db, Config())
                    svc._mt_min_intervals = {k: 0.0 for k in svc._mt_min_intervals}
                    svc._retry_delays = (0.0, 0.0)
                    svc.save_config(
                        {
                            "engine": "ocr_mt",
                            "mt_provider": "deeplx",
                            "mt_base": str(server.make_url("/translate")),
                            "target_lang": "简体中文",
                        }
                    )
                    cfg = svc.get_effective_config()
                    res = await svc._translate_texts_mt(
                        cfg, ["おはよう", "こんにちは", "ありがとう", "さようなら"], "简体中文"
                    )
                    self.assertEqual(len(received), 1)
                    self.assertEqual(
                        received[0], "おはよう\nこんにちは\nありがとう\nさようなら"
                    )
                    self.assertEqual(
                        res, ["ZH:おはよう", "ZH:こんにちは", "ZH:ありがとう", "ZH:さようなら"]
                    )
                finally:
                    await svc.close()
                    db.close()

    async def test_deeplx_retries_on_http_429_and_json_429(self) -> None:
        from aiohttp import web
        from aiohttp.test_utils import TestServer

        calls = 0

        async def handle_deeplx(request: web.Request) -> web.Response:
            nonlocal calls
            calls += 1
            if calls == 1:
                return web.json_response({"code": 429, "message": "too many requests"}, status=429)
            if calls == 2:
                return web.json_response({"code": 429, "message": "rate limited"}, status=200)
            return web.json_response({"code": 200, "data": "早上好"})

        app = web.Application()
        app.router.add_post("/translate", handle_deeplx)
        with tempfile.TemporaryDirectory() as tmp:
            async with TestServer(app) as server:
                db = Database(Path(tmp))
                try:
                    svc = TranslationService(db, Config())
                    svc._mt_min_intervals = {k: 0.0 for k in svc._mt_min_intervals}
                    svc._retry_delays = (0.0, 0.0)
                    svc.save_config(
                        {
                            "engine": "ocr_mt",
                            "mt_provider": "deeplx",
                            "mt_base": str(server.make_url("/translate")),
                            "target_lang": "简体中文",
                        }
                    )
                    res = await svc._translate_texts_mt(
                        svc.get_effective_config(), ["おはよう"], "简体中文"
                    )
                    self.assertEqual(res, ["早上好"])
                    self.assertEqual(calls, 3)
                finally:
                    await svc.close()
                    db.close()

    async def test_deeplx_exhausted_429_reports_friendly_error(self) -> None:
        from aiohttp import web
        from aiohttp.test_utils import TestServer

        calls = 0

        async def handle_deeplx(request: web.Request) -> web.Response:
            nonlocal calls
            calls += 1
            return web.json_response({"code": 429}, status=429)

        app = web.Application()
        app.router.add_post("/translate", handle_deeplx)
        with tempfile.TemporaryDirectory() as tmp:
            async with TestServer(app) as server:
                db = Database(Path(tmp))
                try:
                    svc = TranslationService(db, Config())
                    svc._mt_min_intervals = {k: 0.0 for k in svc._mt_min_intervals}
                    svc._retry_delays = (0.0, 0.0)
                    svc.save_config(
                        {
                            "engine": "ocr_mt",
                            "mt_provider": "deeplx",
                            "mt_base": str(server.make_url("/translate")),
                            "target_lang": "简体中文",
                        }
                    )
                    with self.assertRaises(RuntimeError) as ctx:
                        await svc._translate_texts_mt(
                            svc.get_effective_config(), ["おはよう"], "简体中文"
                        )
                    self.assertIn("429", str(ctx.exception))
                    self.assertIn("限流", str(ctx.exception))
                    self.assertEqual(calls, 3)
                finally:
                    await svc.close()
                    db.close()

    async def test_deeplx_retries_on_http_504_and_json_504(self) -> None:
        from aiohttp import web
        from aiohttp.test_utils import TestServer

        calls = 0
        always_fail = False

        async def handle_deeplx(request: web.Request) -> web.Response:
            nonlocal calls
            calls += 1
            if always_fail:
                return web.json_response({"code": 504, "message": "gateway timeout"}, status=504)
            if calls == 1:
                return web.json_response({"code": 504, "message": "gateway timeout"}, status=504)
            if calls == 2:
                return web.json_response({"code": 504, "message": "upstream timeout"}, status=200)
            return web.json_response({"code": 200, "data": "你好"})

        app = web.Application()
        app.router.add_post("/translate", handle_deeplx)
        with tempfile.TemporaryDirectory() as tmp:
            async with TestServer(app) as server:
                db = Database(Path(tmp))
                try:
                    svc = TranslationService(db, Config())
                    svc._mt_min_intervals = {k: 0.0 for k in svc._mt_min_intervals}
                    svc._retry_delays = (0.0, 0.0)
                    svc.save_config(
                        {
                            "engine": "ocr_mt",
                            "mt_provider": "deeplx",
                            "mt_base": str(server.make_url("/translate")),
                            "target_lang": "简体中文",
                        }
                    )
                    res = await svc._translate_texts_mt(
                        svc.get_effective_config(), ["Hello"], "简体中文"
                    )
                    self.assertEqual(res, ["你好"])
                    self.assertEqual(calls, 3)

                    always_fail = True
                    calls = 0
                    with self.assertRaises(RuntimeError) as ctx:
                        await svc._translate_texts_mt(
                            svc.get_effective_config(), ["Hello"], "简体中文"
                        )
                    self.assertIn("504", str(ctx.exception))
                    self.assertEqual(calls, 3)
                finally:
                    await svc.close()
                    db.close()

    async def test_deeplx_line_mismatch_falls_back_cleanly(self) -> None:
        from aiohttp import web
        from aiohttp.test_utils import TestServer

        received: list[str] = []

        async def handle_deeplx(request: web.Request) -> web.Response:
            body = await request.json()
            text = body["text"]
            received.append(text)
            if "\n" in text:
                # Simulate DeepLX collapsing newlines into one line
                return web.json_response({"code": 200, "data": text.replace("\n", " ")})
            return web.json_response({"code": 200, "data": f"OK:{text}"})

        app = web.Application()
        app.router.add_post("/translate", handle_deeplx)
        with tempfile.TemporaryDirectory() as tmp:
            async with TestServer(app) as server:
                db = Database(Path(tmp))
                try:
                    svc = TranslationService(db, Config())
                    svc._mt_min_intervals = {k: 0.0 for k in svc._mt_min_intervals}
                    svc._retry_delays = (0.0, 0.0)
                    svc.save_config(
                        {
                            "engine": "ocr_mt",
                            "mt_provider": "deeplx",
                            "mt_base": str(server.make_url("/translate")),
                            "target_lang": "简体中文",
                        }
                    )
                    res = await svc._translate_texts_mt(
                        svc.get_effective_config(), ["a", "b", "c"], "简体中文"
                    )
                    self.assertEqual(res, ["OK:a", "OK:b", "OK:c"])
                    self.assertGreater(len(received), 1)
                finally:
                    await svc.close()
                    db.close()

    async def test_translate_page_deduplicates_concurrent_same_page_and_serializes_mt(self) -> None:
        import asyncio
        from aiohttp import web
        from aiohttp.test_utils import TestServer

        active_mt = 0
        max_active_mt = 0

        async def handle_deeplx(request: web.Request) -> web.Response:
            nonlocal active_mt, max_active_mt
            active_mt += 1
            max_active_mt = max(max_active_mt, active_mt)
            await asyncio.sleep(0.05)
            body = await request.json()
            active_mt -= 1
            return web.json_response({"code": 200, "data": f"T:{body['text']}"})

        app = web.Application()
        app.router.add_post("/translate", handle_deeplx)
        with tempfile.TemporaryDirectory() as tmp:
            async with TestServer(app) as server:
                db = Database(Path(tmp))
                try:
                    svc = TranslationService(db, Config())
                    svc._mt_min_intervals = {k: 0.0 for k in svc._mt_min_intervals}
                    svc._retry_delays = (0.0, 0.0)
                    svc.save_config(
                        {
                            "engine": "ocr_mt",
                            "mt_provider": "deeplx",
                            "mt_base": str(server.make_url("/translate")),
                            "target_lang": "简体中文",
                        }
                    )
                    ocr_calls = 0

                    def fake_ocr(_raw: bytes, _lang: str):
                        nonlocal ocr_calls
                        ocr_calls += 1
                        return [{"x": 10.0, "y": 10.0, "w": 20.0, "h": 10.0, "orig": f"line{ocr_calls}", "trans": ""}]

                    with mock.patch("moyu.translate.run_local_ocr", side_effect=fake_ocr):
                        # 1. Two concurrent calls for the same page deduplicate into 1 OCR+MT execution
                        r1, r2 = await asyncio.gather(
                            svc.translate_page(_sample_png(), "bk", 1),
                            svc.translate_page(_sample_png(), "bk", 1),
                        )
                        self.assertEqual(ocr_calls, 1)
                        self.assertEqual(r1["blocks"][0]["trans"], r2["blocks"][0]["trans"])

                        # 2. Two concurrent calls for different pages serialize upstream MT calls
                        r3, r4 = await asyncio.gather(
                            svc.translate_page(_sample_png(), "bk", 2),
                            svc.translate_page(_sample_png(), "bk", 3),
                        )
                        self.assertEqual(ocr_calls, 3)
                        self.assertEqual(max_active_mt, 1)
                        self.assertTrue(r3["blocks"][0]["trans"].startswith("T:line"))
                        self.assertTrue(r4["blocks"][0]["trans"].startswith("T:line"))
                finally:
                    await svc.close()
                    db.close()


if __name__ == "__main__":
    unittest.main()
