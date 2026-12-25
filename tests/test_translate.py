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


if __name__ == "__main__":
    unittest.main()
