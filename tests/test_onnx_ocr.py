"""Unit tests for dual-dir ONNX OCR, nano/small tiers, and full-page LaMa inpainting."""

from __future__ import annotations

import hashlib
import io
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer
import numpy as np
from PIL import Image, ImageDraw

from moyu.onnx_ocr import (
    MODEL_SPECS,
    ModelFileSpec,
    OnnxMangaOcr,
    charspot_decode_result,
    charspot_load_vocab,
    charspot_pad_grid,
    charspot_preprocess,
    compute_webtoon_slices,
    lama_pad_to_multiple,
    pair_texts_and_bubbles,
    parse_ppocr_yaml_dict,
    ppocr_ctc_decode,
    ppocr_preprocess_line,
    sample_bubble_colors,
    split_horizontal_lines,
)


def _png_bytes(im: Image.Image) -> bytes:
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


class TestOnnxOcrHelpers(unittest.TestCase):
    def test_charspot_pad_grid_and_preprocess(self) -> None:
        s, gh, gw = charspot_pad_grid(120, 60, budget=256)
        self.assertGreater(s, 0.0)
        self.assertLessEqual(gh * gw, 256)

        im = Image.new("RGB", (80, 160), (240, 235, 225))
        arr, (fx, fy) = charspot_preprocess(im, budget=256)
        self.assertEqual(arr.dtype, np.uint8)
        self.assertEqual(arr.shape[0], 3)
        self.assertEqual(arr.shape[1] % 16, 0)
        self.assertEqual(arr.shape[2] % 16, 0)
        self.assertGreater(fx, 0.0)
        self.assertGreater(fy, 0.0)

    def test_charspot_vocab_and_decode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vp = Path(tmp) / "vocab.json"
            vp.write_text(json.dumps({"characters": ["あ", "い", "゛"]}), encoding="utf-8")
            vocab = charspot_load_vocab(vp, n_cls=4)
            boxes = np.array([[0, 0, 10, 10], [0, 0, 10, 10], [0, 12, 10, 22], [0, 24, 10, 34]])
            scores = np.array([0.9, 0.85, 0.95, 0.1])
            ids = np.array([0, 2, 1, 99])
            order = np.array([0, 1, 2, 3])
            text, conf = charspot_decode_result(
                order, ids, boxes, scores, vocab, rej_id=99, mark_ids=(2,)
            )
            self.assertEqual(text, "あ゛い")
            self.assertGreater(conf, 0.85)

    def test_parse_ppocr_yaml_dict_and_ctc_decode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            yml = Path(tmp) / "inference.yml"
            yml.write_text(
                "\n".join(
                    [
                        "PostProcess:",
                        "  name: CTCLabelDecode",
                        "  character_dict:",
                        "  - A",
                        "  - ' '",
                        "  - ''''",
                        '  - "!"',
                        "  - 中",
                    ]
                ),
                encoding="utf-8",
            )
            self.assertEqual(parse_ppocr_yaml_dict(yml), ["A", " ", "'", "!", "中"])

        im = Image.new("RGB", (200, 50), (255, 0, 0))
        tensor = ppocr_preprocess_line(im, target_h=48)
        self.assertAlmostEqual(float(tensor[0, 0, 0, 0]), -1.0, places=3)
        self.assertAlmostEqual(float(tensor[0, 2, 0, 0]), 1.0, places=3)

        vocab = ["H", "i", "!"]
        probs = np.zeros((1, 6, 5), dtype=np.float32)
        for t, idx in enumerate([0, 1, 1, 0, 2, 3]):
            probs[0, t, idx] = 0.96
            probs[0, t, (idx + 1) % 5] = 0.04
        text, conf = ppocr_ctc_decode(probs, vocab)
        self.assertEqual(text, "Hi!")
        self.assertGreater(conf, 0.9)

    def test_lama_pad_split_slices_and_pairing(self) -> None:
        padded, h0, w0 = lama_pad_to_multiple(np.zeros((101, 203, 3), dtype=np.float32), 8)
        self.assertEqual((h0, w0), (101, 203))
        self.assertEqual(padded.shape[0] % 8, 0)
        self.assertEqual(padded.shape[1] % 8, 0)

        im = Image.new("RGB", (240, 140), (255, 255, 255))
        draw = ImageDraw.Draw(im)
        draw.rectangle((20, 20, 210, 42), fill=(10, 10, 10))
        draw.rectangle((20, 82, 180, 104), fill=(10, 10, 10))
        self.assertEqual(len(split_horizontal_lines(im)), 2)

        self.assertEqual(compute_webtoon_slices(800, 1200), [(0, 1200)])
        self.assertGreaterEqual(len(compute_webtoon_slices(800, 6000)), 2)

        regions = pair_texts_and_bubbles(
            [
                {"box": (100, 50, 180, 200), "label": 2, "score": 0.9},
                {"box": (400, 50, 480, 200), "label": 1, "score": 0.95},
            ],
            [(80, 40, 200, 220)],
            600,
            800,
        )
        self.assertEqual(len(regions), 2)
        self.assertGreater(regions[0]["x"], regions[1]["x"])
        self.assertTrue(regions[1]["in_bubble"])
        self.assertEqual(sample_bubble_colors(Image.new("RGB", (40, 40), (10, 10, 10)), (0, 0, 40, 40), True)[1], "#f5f5f5")


class TestOnnxMangaOcrManager(unittest.IsolatedAsyncioTestCase):
    async def test_builtin_fallback_tier_selection_and_safe_delete(self) -> None:
        with tempfile.TemporaryDirectory() as user_tmp, tempfile.TemporaryDirectory() as builtin_tmp:
            user_dir = Path(user_tmp)
            builtin_dir = Path(builtin_tmp)

            for spec in MODEL_SPECS:
                if spec.group in ("detector", "charspot_nano", "ppocrv5"):
                    p = builtin_dir / spec.rel_path
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_bytes(b"builtin")

            mgr = OnnxMangaOcr(user_dir, builtin_dir=builtin_dir)
            st = mgr.get_status("auto", "auto")
            self.assertTrue(st["ready"])
            self.assertTrue(st["groups"]["detector"]["builtin"])
            self.assertTrue(st["groups"]["charspot_nano"]["builtin"])
            self.assertFalse(st["groups"]["charspot_small"]["ready"])
            self.assertFalse(st["groups"]["lama"]["ready"])
            self.assertEqual(st["effective_charspot"], "nano")

            # Add user-downloaded small upgrade -> auto switches to small
            for spec in MODEL_SPECS:
                if spec.group == "charspot_small":
                    p = user_dir / spec.rel_path
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_bytes(b"small")
            self.assertEqual(mgr.resolve_charspot_tier("auto"), "small")

            # Deleting models removes user dir only; built-in stays intact
            after = mgr.delete_models(["detector", "charspot_small"])
            self.assertTrue(after["groups"]["detector"]["ready"])
            self.assertFalse(after["groups"]["charspot_small"]["ready"])
            self.assertEqual(mgr.resolve_charspot_tier("auto"), "nano")

    async def test_full_page_lama_inpainting_preserves_unmasked_pixels_and_unloads(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mgr = OnnxMangaOcr(Path(tmp))

            class _FakeLama:
                def run(self, _out, feeds):
                    img = feeds["image"]
                    mask = feeds["mask"]
                    # Verify padded to multiples of 8
                    self.assert_shape = (img.shape[2] % 8, img.shape[3] % 8)
                    # Paint masked area pure white (1.0)
                    out = img.copy()
                    m = np.broadcast_to(mask > 0.5, out.shape)
                    out[m] = 1.0
                    return [out]

            fake = _FakeLama()
            mgr._lama_sess = fake
            mgr._lama_input_names = ("image", "mask")

            im = Image.new("RGB", (101, 103), (20, 40, 200))
            mask = Image.new("L", (101, 103), 0)
            ImageDraw.Draw(mask).rectangle((40, 40, 60, 60), fill=255)

            with mock.patch("moyu.onnx_ocr.runtime_available", return_value=True):
                result = mgr.inpaint_lama(im, mask, max_side=2048)

            self.assertEqual(fake.assert_shape, (0, 0))
            self.assertEqual(result.size, (101, 103))
            # Unmasked corner pixel untouched
            self.assertEqual(result.getpixel((5, 5)), (20, 40, 200))
            # Masked center pixel turned white
            r, g, b = result.getpixel((50, 50))
            self.assertGreater(r, 240)
            self.assertGreater(g, 240)
            self.assertGreater(b, 240)

            self.assertTrue(mgr.unload_lama())
            self.assertIsNone(mgr._lama_sess)

    async def test_download_verify_sha256_and_idle_unload(self) -> None:
        payload = b"fake-onnx-model-bytes"
        good_sha = hashlib.sha256(payload).hexdigest()
        fake_spec = ModelFileSpec(
            group="detector",
            rel_path="detector/detector-v4-s_int8.onnx",
            repo_id="test/det",
            filename="detector-v4-s_int8.onnx",
            size=len(payload),
            sha256=good_sha,
        )

        async def handle_file(_req: web.Request) -> web.Response:
            return web.Response(body=payload)

        app = web.Application()
        app.router.add_get("/test/det/resolve/main/detector-v4-s_int8.onnx", handle_file)

        with tempfile.TemporaryDirectory() as tmp:
            mgr = OnnxMangaOcr(Path(tmp))
            async with TestServer(app) as server:
                async with aiohttp.ClientSession() as session:
                    with mock.patch("moyu.onnx_ocr.MODEL_SPECS", (fake_spec,)):
                        st = await mgr.download_models(
                            session,
                            groups=["detector"],
                            hf_endpoint=str(server.make_url("")),
                        )
                        self.assertTrue(st["groups"]["detector"]["ready"])
                        self.assertEqual(st["download"]["progress"], 100)

                    mgr._det_sess = object()
                    mgr._last_used = time.monotonic() - 999.0
                    self.assertTrue(mgr.maybe_unload_idle(idle_sec=10.0))
                    self.assertIsNone(mgr._det_sess)

                    mgr.delete_models(["detector"])
                    bad_spec = ModelFileSpec(
                        group="detector",
                        rel_path="detector/detector-v4-s_int8.onnx",
                        repo_id="test/det",
                        filename="detector-v4-s_int8.onnx",
                        size=len(payload),
                        sha256="0" * 64,
                    )
                    with mock.patch("moyu.onnx_ocr.MODEL_SPECS", (bad_spec,)):
                        with self.assertRaises(RuntimeError) as ctx:
                            await mgr.download_models(
                                session,
                                groups=["detector"],
                                hf_endpoint=str(server.make_url("")),
                            )
                        self.assertIn("SHA-256", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
