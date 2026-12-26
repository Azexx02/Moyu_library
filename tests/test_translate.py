"""Unit tests for ONNX-first two-layer comic translation (no Tesseract)."""

from __future__ import annotations

import asyncio
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import TestServer
from PIL import Image

from moyu.config import Config
from moyu.db import Database
from moyu.translate import (
    TranslationService,
    _enrich_vision_blocks,
    _extract_json_string_array,
    map_target_lang,
    parse_translation_blocks,
    prepare_image_for_vision,
)


def _sample_png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (600, 800), "white").save(buf, "PNG")
    return buf.getvalue()


class TestTranslation(unittest.IsolatedAsyncioTestCase):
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

    def test_extract_json_string_array(self) -> None:
        self.assertEqual(_extract_json_string_array('["啊","走吧"]'), ["啊", "走吧"])
        self.assertEqual(
            _extract_json_string_array('```json\n["喂！","等等我"]\n```'),
            ["喂！", "等等我"],
        )
        self.assertEqual(
            _extract_json_string_array('好的：{"translations": ["行吧"]}'),
            ["行吧"],
        )
        self.assertIsNone(_extract_json_string_array("not json at all"))

    async def test_onnx_plus_mt_and_tier_cache_separation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp))
            try:
                svc = TranslationService(db, Config(state_dir=Path(tmp)))
                saved = svc.save_config(
                    {
                        "ocr_engine": "onnx",
                        "onnx_mode": "ja",
                        "charspot_tier": "nano",
                        "mt_provider": "deeplx",
                        "mt_base": "http://127.0.0.1:1188/translate",
                        "target_lang": "简体中文",
                    }
                )
                self.assertTrue(saved["enabled"])
                self.assertEqual(saved["ocr_engine"], "onnx")
                self.assertEqual(saved["charspot_tier"], "nano")

                fake_regions = [
                    {
                        "x": 10.0,
                        "y": 20.0,
                        "w": 30.0,
                        "h": 15.0,
                        "orig": "おはよう",
                        "trans": "",
                        "in_bubble": True,
                        "bg": "#ffffff",
                        "fg": "#111111",
                        "vertical": True,
                    }
                ]
                with (
                    mock.patch.object(svc.onnx_ocr, "run_ocr", return_value=fake_regions) as m_ocr,
                    mock.patch.object(svc, "_translate_texts_mt", return_value=["早啊！"]) as m_mt,
                ):
                    res1 = await svc.translate_page(_sample_png(), "book1", 1)
                    self.assertFalse(res1["cached"])
                    self.assertEqual(res1["ocr_engine"], "onnx")
                    self.assertEqual(res1["mt_provider"], "deeplx")
                    self.assertEqual(res1["blocks"][0]["trans"], "早啊！")
                    m_ocr.assert_called_once()
                    m_mt.assert_called_once()

                    # Cache hit under onnx:nano:deeplx
                    res2 = await svc.translate_page(_sample_png(), "book1", 1)
                    self.assertTrue(res2["cached"])
                    m_ocr.assert_called_once()

                    # Switching tier to small isolates the cache key
                    svc.save_config({"charspot_tier": "small"})
                    res3 = await svc.translate_page(_sample_png(), "book1", 1)
                    self.assertFalse(res3["cached"])
                    self.assertEqual(m_ocr.call_count, 2)
            finally:
                await svc.close()
                db.close()

    async def test_legacy_engines_migrate_to_onnx(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp))
            try:
                svc = TranslationService(db, Config(state_dir=Path(tmp)))
                for legacy in ("ocr_mt", "tesseract"):
                    db.set_setting("translate_engine", legacy)
                    db.set_setting("translate_ocr_engine", "")
                    db.set_setting("translate_mt_provider", "")
                    cfg = svc.get_effective_config()
                    self.assertEqual(cfg.ocr_engine, "onnx")

                db.set_setting("translate_engine", "vision_llm")
                db.set_setting("translate_ocr_engine", "")
                db.set_setting("translate_mt_provider", "")
                db.set_setting("translate_api_base", "https://api.example.com/v1")
                db.set_setting("translate_api_key", "sk-legacy")
                cfg = svc.get_effective_config()
                self.assertEqual(cfg.ocr_engine, "vision_llm")
                self.assertTrue(cfg.enabled)

                db.set_setting("translate_mt_provider", "openai_text")
                self.assertEqual(svc.get_effective_config().mt_provider, "llm")
            finally:
                await svc.close()
                db.close()

    async def test_vision_llm_all_language_pipeline_and_enrichment(self) -> None:
        b64, mime = prepare_image_for_vision(_sample_png(), max_dim=400)
        self.assertEqual(mime, "image/jpeg")
        self.assertTrue(len(b64) > 50)

        enriched = _enrich_vision_blocks(
            _sample_png(),
            [{"x": 10.0, "y": 10.0, "w": 20.0, "h": 40.0, "orig": "¡Hola!", "trans": "嗨！", "in_bubble": True}],
        )
        self.assertTrue(enriched[0]["in_bubble"])
        self.assertTrue(enriched[0]["vertical"])
        self.assertTrue(enriched[0]["bg"].startswith("#"))

        async def handle_vision(request: web.Request) -> web.Response:
            body = await request.json()
            self.assertEqual(body["messages"][0]["content"][1]["type"], "image_url")
            return web.json_response(
                {
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    [
                                        {
                                            "bbox": [100, 100, 350, 300],
                                            "orig": "¡Buenos días!",
                                            "trans": "早上好呀！",
                                            "in_bubble": True,
                                        }
                                    ],
                                    ensure_ascii=False,
                                )
                            }
                        }
                    ]
                }
            )

        app = web.Application()
        app.router.add_post("/v1/chat/completions", handle_vision)
        with tempfile.TemporaryDirectory() as tmp:
            async with TestServer(app) as server:
                db = Database(Path(tmp))
                try:
                    svc = TranslationService(db, Config(state_dir=Path(tmp)))
                    svc.save_config(
                        {
                            "ocr_engine": "vision_llm",
                            "api_base": str(server.make_url("/v1")),
                            "model": "gpt-4o-mini",
                            "target_lang": "简体中文",
                        }
                    )
                    blocks, cfg, lang = await svc.translate_image_to_blocks(_sample_png())
                    self.assertEqual(cfg.ocr_engine, "vision_llm")
                    self.assertEqual(lang, "简体中文")
                    self.assertEqual(len(blocks), 1)
                    self.assertEqual(blocks[0]["trans"], "早上好呀！")
                    self.assertTrue(blocks[0]["in_bubble"])
                    self.assertTrue(blocks[0]["bg"].startswith("#"))

                    res = await svc.translate_page(_sample_png(), "bk_es", 1)
                    self.assertFalse(res["cached"])
                    self.assertEqual(res["mt_provider"], "")
                    res2 = await svc.translate_page(_sample_png(), "bk_es", 1)
                    self.assertTrue(res2["cached"])
                finally:
                    await svc.close()
                    db.close()

    async def test_colloquial_llm_batch_and_binary_split_fallback(self) -> None:
        calls: list[list[str]] = []

        async def handle_chat(request: web.Request) -> web.Response:
            body = await request.json()
            self.assertEqual(body["messages"][0]["role"], "system")
            items = json.loads(body["messages"][1]["content"])
            calls.append(items)
            if len(items) == 2:
                return web.json_response(
                    {"choices": [{"message": {"content": json.dumps(["merged"])}}]}
                )
            return web.json_response(
                {
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps([f"口语:{items[0]}"], ensure_ascii=False)
                            }
                        }
                    ]
                }
            )

        app = web.Application()
        app.router.add_post("/v1/chat/completions", handle_chat)
        with tempfile.TemporaryDirectory() as tmp:
            async with TestServer(app) as server:
                db = Database(Path(tmp))
                try:
                    svc = TranslationService(db, Config(state_dir=Path(tmp)))
                    svc._mt_min_intervals = {k: 0.0 for k in svc._mt_min_intervals}
                    svc.save_config(
                        {
                            "ocr_engine": "onnx",
                            "mt_provider": "llm",
                            "api_base": str(server.make_url("/v1")),
                            "model": "sakura-14b",
                            "target_lang": "简体中文",
                        }
                    )
                    res = await svc._translate_texts_mt(
                        svc.get_effective_config(), ["おい！", "待てよ"], "简体中文"
                    )
                    self.assertEqual(res, ["口语:おい！", "口语:待てよ"])
                    self.assertEqual(len(calls), 3)
                finally:
                    await svc.close()
                    db.close()

    def test_clear_key_overrides_env_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp))
            try:
                env_cfg = Config(
                    translate_ocr_engine="onnx",
                    translate_mt_provider="deepl",
                    translate_mt_key="env-mt-key",
                    translate_api_base="https://api.example.com/v1",
                    translate_api_key="env-llm-key",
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

    async def test_deeplx_batches_retries_and_fallback(self) -> None:
        calls = 0
        mode = "batch"

        async def handle_deeplx(request: web.Request) -> web.Response:
            nonlocal calls
            calls += 1
            body = await request.json()
            text = body["text"]
            if mode == "batch":
                lines = text.split("\n")
                return web.json_response({"code": 200, "data": "\n".join(f"ZH:{ln}" for ln in lines)})
            if mode == "retry429":
                if calls == 1:
                    return web.json_response({"code": 429}, status=429)
                if calls == 2:
                    return web.json_response({"code": 429}, status=200)
                return web.json_response({"code": 200, "data": "早上好"})
            if mode == "retry504":
                if calls == 1:
                    return web.json_response({"code": 504}, status=504)
                return web.json_response({"code": 200, "data": "你好"})
            if "\n" in text:
                return web.json_response({"code": 200, "data": text.replace("\n", " ")})
            return web.json_response({"code": 200, "data": f"OK:{text}"})

        app = web.Application()
        app.router.add_post("/translate", handle_deeplx)
        with tempfile.TemporaryDirectory() as tmp:
            async with TestServer(app) as server:
                db = Database(Path(tmp))
                try:
                    svc = TranslationService(db, Config(state_dir=Path(tmp)))
                    svc._mt_min_intervals = {k: 0.0 for k in svc._mt_min_intervals}
                    svc._retry_delays = (0.0, 0.0)
                    svc.save_config(
                        {
                            "ocr_engine": "onnx",
                            "mt_provider": "deeplx",
                            "mt_base": str(server.make_url("/translate")),
                            "target_lang": "简体中文",
                        }
                    )
                    cfg = svc.get_effective_config()

                    res = await svc._translate_texts_mt(cfg, ["a", "b", "c"], "简体中文")
                    self.assertEqual(res, ["ZH:a", "ZH:b", "ZH:c"])
                    self.assertEqual(calls, 1)

                    mode = "retry429"
                    calls = 0
                    self.assertEqual(await svc._translate_texts_mt(cfg, ["おはよう"], "简体中文"), ["早上好"])
                    self.assertEqual(calls, 3)

                    mode = "retry504"
                    calls = 0
                    self.assertEqual(await svc._translate_texts_mt(cfg, ["Hello"], "简体中文"), ["你好"])
                    self.assertEqual(calls, 2)

                    mode = "mismatch"
                    calls = 0
                    self.assertEqual(await svc._translate_texts_mt(cfg, ["a", "b", "c"], "简体中文"), ["OK:a", "OK:b", "OK:c"])
                    self.assertGreater(calls, 1)
                finally:
                    await svc.close()
                    db.close()

    async def test_translate_page_deduplicates_concurrent_same_page_and_serializes_mt(self) -> None:
        active_mt = 0
        max_active_mt = 0

        async def handle_deeplx(request: web.Request) -> web.Response:
            nonlocal active_mt, max_active_mt
            active_mt += 1
            max_active_mt = max(max_active_mt, active_mt)
            await asyncio.sleep(0.04)
            body = await request.json()
            active_mt -= 1
            return web.json_response({"code": 200, "data": f"T:{body['text']}"})

        app = web.Application()
        app.router.add_post("/translate", handle_deeplx)
        with tempfile.TemporaryDirectory() as tmp:
            async with TestServer(app) as server:
                db = Database(Path(tmp))
                try:
                    svc = TranslationService(db, Config(state_dir=Path(tmp)))
                    svc._mt_min_intervals = {k: 0.0 for k in svc._mt_min_intervals}
                    svc._retry_delays = (0.0, 0.0)
                    svc.save_config(
                        {
                            "ocr_engine": "onnx",
                            "mt_provider": "deeplx",
                            "mt_base": str(server.make_url("/translate")),
                            "target_lang": "简体中文",
                        }
                    )
                    ocr_calls = 0

                    def fake_ocr(_raw: bytes, _mode: str, _tier: str):
                        nonlocal ocr_calls
                        ocr_calls += 1
                        return [
                            {
                                "x": 10.0,
                                "y": 10.0,
                                "w": 20.0,
                                "h": 10.0,
                                "orig": f"line{ocr_calls}",
                                "trans": "",
                            }
                        ]

                    with mock.patch.object(svc.onnx_ocr, "run_ocr", side_effect=fake_ocr):
                        r1, r2 = await asyncio.gather(
                            svc.translate_page(_sample_png(), "bk", 1),
                            svc.translate_page(_sample_png(), "bk", 1),
                        )
                        self.assertEqual(ocr_calls, 1)
                        self.assertEqual(r1["blocks"][0]["trans"], r2["blocks"][0]["trans"])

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
