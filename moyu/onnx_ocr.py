"""Lightweight CPU-friendly ONNX comic detection, OCR, and optional batch LaMa inpainting.

Built-in Docker starter pack (~35.5 MB total, stored read-only under ``builtin_dir``):
  - detector      : ogkalu/comic-text-and-bubble-detector (RT-DETR-v2 INT8, 11.1 MB)
  - charspot_nano : muscgab/manga-ocr-charspot-v2-nano (Japanese manga OCR, 7.8 MB)
  - ppocrv5       : PaddlePaddle/PP-OCRv5_mobile_rec_onnx (EN / ZH / multi OCR, 16.5 MB)

Optional on-demand upgrades (stored persistently under writable ``<state_dir>/models/onnx/``):
  - charspot_small : muscgab/manga-ocr-charspot-v2-small (Higher-accuracy Japanese OCR, 41.8 MB)
  - lama           : ogkalu/lama-manga-onnx-dynamic (Full-page background inpainting for batch baking, 206 MB)
"""

from __future__ import annotations

import asyncio
import gc
import hashlib
import io
import ipaddress
import json
import logging
import math
import os
import re
import shutil
import threading
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp
from PIL import Image, ImageFilter, ImageOps

logger = logging.getLogger("moyu.onnx_ocr")

DEFAULT_HF_ENDPOINT = "https://huggingface.co"
DEFAULT_IDLE_UNLOAD_SEC = 180.0
VALID_ONNX_MODES = ("auto", "ja", "multi")
VALID_CHARSPOT_TIERS = ("auto", "small", "nano")
MODEL_GROUPS = ("detector", "charspot_nano", "charspot_small", "ppocrv5", "lama")
BUILTIN_MODEL_GROUPS = ("detector", "charspot_nano", "ppocrv5")

_CHARSPOT_COMBOS = [a + b for a in "!?" for b in "!?"] + [
    a + b + c for a in "!?" for b in "!?" for c in "!?"
]
_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")
_KANA_RE = re.compile(r"[\u3040-\u30ff]")
_HAS_CONTENT_RE = re.compile(r"[A-Za-z0-9\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")
_GARBAGE_ONLY_RE = re.compile(
    r"""^[\s\W_0-9|lI!¡\-—–_=~`'":;.,/\\()\[\]{}<>*+#@^]+$"""
)


@dataclass(frozen=True)
class ModelFileSpec:
    group: str
    rel_path: str
    repo_id: str
    filename: str
    size: int
    sha256: str


MODEL_SPECS: tuple[ModelFileSpec, ...] = (
    ModelFileSpec(
        group="detector",
        rel_path="detector/detector-v4-s_int8.onnx",
        repo_id="ogkalu/comic-text-and-bubble-detector",
        filename="detector-v4-s_int8.onnx",
        size=11_120_765,
        sha256="5fe9e4f576e49d4e7e8b0e029d6d3cdc252abd4694113e1cae120e62c931ea79",
    ),
    ModelFileSpec(
        group="charspot_nano",
        rel_path="charspot_nano/model.onnx",
        repo_id="muscgab/manga-ocr-charspot-v2-nano",
        filename="model.onnx",
        size=7_821_230,
        sha256="32517d96e431a46f666a9ce57a7f183ebf3bbdd6f6f78eda414db06a32b7e3e8",
    ),
    ModelFileSpec(
        group="charspot_nano",
        rel_path="charspot_nano/config.json",
        repo_id="muscgab/manga-ocr-charspot-v2-nano",
        filename="config.json",
        size=1_232,
        sha256="c9cfd51792df5216582ed7518d6a9fa6c4394e47102036eed2a5d2684c32427e",
    ),
    ModelFileSpec(
        group="charspot_nano",
        rel_path="charspot_nano/vocab.json",
        repo_id="muscgab/manga-ocr-charspot-v2-nano",
        filename="vocab.json",
        size=62_244,
        sha256="9f72fc7852b1432bcb61b3b94b2e4cd8abef52b01e9051550a6a3070e2b314d5",
    ),
    ModelFileSpec(
        group="charspot_small",
        rel_path="charspot_small/model.onnx",
        repo_id="muscgab/manga-ocr-charspot-v2-small",
        filename="model.onnx",
        size=41_786_764,
        sha256="a59168f5c5eda42fb9b180788364d4c235c06e1a20880236ae97baf3edf02e0a",
    ),
    ModelFileSpec(
        group="charspot_small",
        rel_path="charspot_small/config.json",
        repo_id="muscgab/manga-ocr-charspot-v2-small",
        filename="config.json",
        size=1_268,
        sha256="4ca8f94331e1f57d3d39299e4bab1a9c72b8c855599cf48ab057677a4818ab9d",
    ),
    ModelFileSpec(
        group="charspot_small",
        rel_path="charspot_small/vocab.json",
        repo_id="muscgab/manga-ocr-charspot-v2-small",
        filename="vocab.json",
        size=62_244,
        sha256="9f72fc7852b1432bcb61b3b94b2e4cd8abef52b01e9051550a6a3070e2b314d5",
    ),
    ModelFileSpec(
        group="ppocrv5",
        rel_path="ppocrv5/inference.onnx",
        repo_id="PaddlePaddle/PP-OCRv5_mobile_rec_onnx",
        filename="inference.onnx",
        size=16_534_782,
        sha256="da72dc72ca4dc220df0dfde68c1dedc31c58d3e76a25871122e5056227d50092",
    ),
    ModelFileSpec(
        group="ppocrv5",
        rel_path="ppocrv5/inference.yml",
        repo_id="PaddlePaddle/PP-OCRv5_mobile_rec_onnx",
        filename="inference.yml",
        size=148_345,
        sha256="",
    ),
    ModelFileSpec(
        group="lama",
        rel_path="lama/lama-manga-dynamic.onnx",
        repo_id="ogkalu/lama-manga-onnx-dynamic",
        filename="lama-manga-dynamic.onnx",
        size=206_291_843,
        sha256="de31ffa5ba26916b8ea35319f6c12151ff9654d4261bccf0583a69bb095315f9",
    ),
)

GROUP_META: dict[str, dict[str, str]] = {
    "detector": {
        "label": "气泡与文字检测",
        "detail": "RT-DETR-v2 INT8（异形/爆炸/无边框气泡，Docker 内置）",
    },
    "charspot_nano": {
        "label": "日漫 OCR（轻量内置）",
        "detail": "CharSpot v2-nano（极速竖排识别，Docker 内置）",
    },
    "charspot_small": {
        "label": "日漫 OCR（高精度升级）",
        "detail": "CharSpot v2-small（手写/拟声词更准，可选下载）",
    },
    "ppocrv5": {
        "label": "英/中/多语 OCR",
        "detail": "PP-OCRv5 mobile（英文/中文/数字横排，Docker 内置）",
    },
    "lama": {
        "label": "LaMa 整页背景擦字",
        "detail": "lama-manga-dynamic（仅后台整本精译使用，实时阅读不加载）",
    },
}


def runtime_available() -> bool:
    """Return True if ``numpy`` and ``onnxruntime`` can be imported."""
    try:
        import numpy  # noqa: F401
        import onnxruntime  # noqa: F401

        return True
    except ImportError:
        return False


def required_groups_for_mode(mode: str, charspot_tier: str = "auto") -> tuple[str, ...]:
    norm = mode.strip().lower() if mode else "auto"
    tier = charspot_tier.strip().lower() if charspot_tier else "auto"
    ja_group = "charspot_small" if tier == "small" else "charspot_nano"
    if norm == "ja":
        return ("detector", ja_group)
    if norm == "multi":
        return ("detector", "ppocrv5")
    return ("detector", ja_group, "ppocrv5")


def normalize_hf_endpoint(raw: str) -> str:
    cleaned = raw.strip().rstrip("/")
    if not cleaned:
        return DEFAULT_HF_ENDPOINT
    if any(ord(ch) < 32 or ch.isspace() for ch in cleaned):
        raise ValueError("模型下载镜像地址不能包含空格或控制字符。")
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise ValueError("模型下载镜像地址必须以 http:// 或 https:// 开头。")
    if parsed.username or parsed.password:
        raise ValueError("模型下载镜像地址不能包含内嵌账号密码。")
    try:
        ip = ipaddress.ip_address(parsed.hostname)
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
            raise ValueError("模型下载镜像地址不允许指向特殊保留地址。")
    except ValueError as exc:
        if "不允许" in str(exc):
            raise
    if len(cleaned) > 300:
        raise ValueError("模型下载镜像地址过长。")
    return cleaned


def _clamp(value: float, low: float = 0.0, high: float = 100.0) -> float:
    return max(low, min(high, value))


def _box_iou(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> float:
    ax1, ay1, ax2, ay2 = a
    bx1, by1, bx2, by2 = b
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    inter = max(0, ix2 - ix1) * max(0, iy2 - iy1)
    if inter <= 0:
        return 0.0
    union = max(0, ax2 - ax1) * max(0, ay2 - ay1) + max(0, bx2 - bx1) * max(0, by2 - by1) - inter
    return inter / float(union) if union > 0 else 0.0


def _is_garbage_text(text: str) -> bool:
    cleaned = text.strip()
    if not cleaned:
        return True
    if not _HAS_CONTENT_RE.search(cleaned):
        return True
    if _GARBAGE_ONLY_RE.match(cleaned):
        return True
    return False


# ---------------------------------------------------------------------------
# Pure preprocessing / decoding helpers (unit-testable without real weights)
# ---------------------------------------------------------------------------


def _unquote_yaml_scalar(raw: str) -> str:
    if len(raw) >= 2 and raw[0] == "'" and raw[-1] == "'":
        return raw[1:-1].replace("''", "'")
    if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
        inner = raw[1:-1]
        try:
            return json.loads(f'"{inner}"')
        except json.JSONDecodeError:
            return inner.replace('\\"', '"').replace("\\\\", "\\")
    return raw


def parse_ppocr_yaml_dict(yml_path: Path) -> list[str]:
    """Parse ``PostProcess.character_dict`` from PaddleOCR ``inference.yml`` without PyYAML."""
    text = yml_path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    in_dict = False
    list_indent: int | None = None
    chars: list[str] = []

    for line in lines:
        stripped = line.strip()
        if not in_dict:
            if stripped == "character_dict:":
                in_dict = True
            continue
        if not stripped:
            continue
        indent = len(line) - len(line.lstrip(" "))
        if stripped.startswith("- ") or stripped == "-":
            if list_indent is None:
                list_indent = indent
            elif indent < list_indent:
                break
            val = line[indent + 1 :]
            if val.startswith(" "):
                val = val[1:]
            chars.append(_unquote_yaml_scalar(val))
        else:
            if list_indent is not None and indent <= list_indent:
                break
            if not stripped.startswith("#"):
                break
    return chars


def charspot_pad_grid(height: int, width: int, budget: int = 256) -> tuple[float, int, int]:
    """Compute CharSpot scale factor and 16-px grid dimensions fitting ``budget`` cells."""
    h = max(1, int(height))
    w = max(1, int(width))
    lo, hi = 1e-4, 1000.0
    for _ in range(60):
        mid = (lo + hi) * 0.5
        if math.ceil(h * mid / 14.0) * math.ceil(w * mid / 14.0) <= budget:
            lo = mid
        else:
            hi = mid
    return lo * 16.0 / 14.0, max(1, math.ceil(h * lo / 14.0)), max(1, math.ceil(w * lo / 14.0))


def charspot_preprocess(img: Image.Image, budget: int = 256) -> tuple[Any, tuple[float, float]]:
    """Resize RGB crop to CharSpot 16-px cell grid with median border padding."""
    import numpy as np

    rgb = img.convert("RGB")
    s, gh, gw = charspot_pad_grid(rgb.height, rgb.width, budget=budget)
    rw = max(1, min(gw * 16, round(rgb.width * s)))
    rh = max(1, min(gh * 16, round(rgb.height * s)))
    small = rgb.resize((rw, rgb.height), Image.Resampling.BICUBIC).resize(
        (rw, rh), Image.Resampling.BICUBIC
    )
    small_arr = np.asarray(small, np.uint8)
    border = np.concatenate(
        [small_arr[0], small_arr[-1], small_arr[:, 0], small_arr[:, -1]]
    )
    arr = np.empty((gh * 16, gw * 16, 3), np.uint8)
    arr[:] = np.median(border, axis=0).astype(np.uint8)
    arr[:rh, :rw] = small_arr
    return np.ascontiguousarray(arr.transpose(2, 0, 1)), (
        rgb.width / float(rw),
        rgb.height / float(rh),
    )


def charspot_load_vocab(vocab_path: Path, n_cls: int = 6818) -> list[str]:
    """Load CharSpot ``vocab.json`` and append standard punctuation combos."""
    data = json.loads(vocab_path.read_text(encoding="utf-8"))
    chars = list(data["characters"])
    return chars + [""] * max(0, n_cls - len(chars)) + _CHARSPOT_COMBOS


def charspot_decode_result(
    order: Any,
    ids: Any,
    boxes: Any,
    scores: Any,
    out_str: list[str],
    *,
    rej_id: int | None = None,
    mark_ids: tuple[int, ...] = (),
) -> tuple[str, float]:
    """Decode CharSpot ONNX output tensors into ``(text, mean_score)``."""
    import numpy as np

    seq = order.tolist() if hasattr(order, "tolist") else list(order)
    if not seq:
        return "", 0.0
    mark_set = set(mark_ids)
    chars: list[str] = []
    kept_scores: list[float] = []
    prev_idx = -1
    for k in seq:
        cid = int(ids[k])
        if rej_id is not None and cid == rej_id:
            continue
        if cid < 0 or cid >= len(out_str):
            continue
        if cid in mark_set and prev_idx >= 0 and chars:
            if np.array_equal(boxes[k], boxes[prev_idx]):
                chars[-1] += out_str[cid]
                continue
        prev_idx = k
        chars.append(out_str[cid])
        kept_scores.append(float(scores[k]))
    if not chars:
        return "", 0.0
    return "".join(chars).strip(), sum(kept_scores) / max(1, len(kept_scores))


def ppocr_preprocess_line(
    img: Image.Image, target_h: int = 48, max_w: int = 2048
) -> Any:
    """Convert an RGB line crop into normalized BGR ``float32 [1, 3, 48, W]``."""
    import numpy as np

    rgb = img.convert("RGB")
    w, h = max(1, rgb.width), max(1, rgb.height)
    scale = target_h / float(h)
    nw = max(8, min(max_w, int(round(w * scale))))
    resized = rgb.resize((nw, target_h), Image.Resampling.BICUBIC)
    arr = np.asarray(resized, dtype=np.float32)
    bgr = arr[:, :, ::-1]
    norm = (bgr / 255.0 - 0.5) / 0.5
    chw = np.ascontiguousarray(norm.transpose(2, 0, 1))
    return chw[np.newaxis, ...]


def ppocr_ctc_decode(logits: Any, char_dict: list[str]) -> tuple[str, float]:
    """Greedy CTC decode for PP-OCRv5 recognition output."""
    import numpy as np

    arr = np.asarray(logits, dtype=np.float32)
    if arr.ndim == 3:
        arr = arr[0]
    if arr.ndim != 2 or arr.shape[0] == 0:
        return "", 0.0

    row_min = float(arr.min())
    row_max = float(arr.max())
    if row_min < -0.01 or row_max > 1.01:
        shifted = arr - arr.max(axis=1, keepdims=True)
        exps = np.exp(shifted)
        probs = exps / np.maximum(exps.sum(axis=1, keepdims=True), 1e-8)
    else:
        probs = arr

    indices = np.argmax(probs, axis=1)
    max_probs = probs[np.arange(probs.shape[0]), indices]

    chars: list[str] = []
    confs: list[float] = []
    prev = -1
    dict_len = len(char_dict)
    for t, raw_idx in enumerate(indices):
        idx = int(raw_idx)
        if idx == 0 or idx == prev:
            prev = idx
            continue
        prev = idx
        pos = idx - 1
        if 0 <= pos < dict_len:
            chars.append(char_dict[pos])
            confs.append(float(max_probs[t]))
        elif pos == dict_len:
            chars.append(" ")
            confs.append(float(max_probs[t]))

    if not chars:
        return "", 0.0
    return "".join(chars).strip(), sum(confs) / max(1, len(confs))


def lama_pad_to_multiple(arr_hwc: Any, multiple: int = 8) -> tuple[Any, int, int]:
    """Pad an HWC or HW array on bottom/right with edge replication to a multiple of ``multiple``."""
    import numpy as np

    h, w = arr_hwc.shape[:2]
    pad_h = (multiple - h % multiple) % multiple
    pad_w = (multiple - w % multiple) % multiple
    if pad_h == 0 and pad_w == 0:
        return arr_hwc, h, w
    if arr_hwc.ndim == 3:
        padded = np.pad(arr_hwc, ((0, pad_h), (0, pad_w), (0, 0)), mode="edge")
    else:
        padded = np.pad(arr_hwc, ((0, pad_h), (0, pad_w)), mode="constant", constant_values=0)
    return padded, h, w


def split_horizontal_lines(crop_rgb: Image.Image) -> list[Image.Image]:
    """Split a multi-line horizontal text block crop into horizontal line strips."""
    w, h = crop_rgb.size
    if h <= 64 or w < 24:
        return [crop_rgb]

    gray = crop_rgb.convert("L")
    arr = gray.tobytes()
    step = max(1, len(arr) // 512)
    sample = sorted(arr[::step])
    bg_med = sample[len(sample) // 2] if sample else 245
    dark_text = bg_med >= 128

    row_ink = [0] * h
    for y in range(h):
        off = y * w
        cnt = 0
        if dark_text:
            thr = max(60, bg_med - 55)
            for x in range(w):
                if arr[off + x] < thr:
                    cnt += 1
        else:
            thr = min(200, bg_med + 55)
            for x in range(w):
                if arr[off + x] > thr:
                    cnt += 1
        row_ink[y] = cnt

    peak = max(row_ink) if row_ink else 0
    if peak < 3:
        return [crop_rgb]
    active_thr = max(2, int(w * 0.02), int(peak * 0.08))

    bands: list[tuple[int, int]] = []
    start: int | None = None
    for y, ink in enumerate(row_ink):
        if ink >= active_thr:
            if start is None:
                start = y
        elif start is not None:
            if y - start >= 6:
                bands.append((start, y))
            start = None
    if start is not None and h - start >= 6:
        bands.append((start, h))

    if len(bands) <= 1:
        return [crop_rgb]

    merged: list[tuple[int, int]] = [bands[0]]
    for b_start, b_end in bands[1:]:
        p_start, p_end = merged[-1]
        if b_start - p_end <= 3:
            merged[-1] = (p_start, b_end)
        else:
            merged.append((b_start, b_end))

    if len(merged) <= 1:
        return [crop_rgb]

    strips: list[Image.Image] = []
    for y1, y2 in merged:
        pad = max(2, int((y2 - y1) * 0.14))
        sy1 = max(0, y1 - pad)
        sy2 = min(h, y2 + pad)
        if sy2 - sy1 >= 8:
            strips.append(crop_rgb.crop((0, sy1, w, sy2)))
    return strips or [crop_rgb]


def sample_bubble_colors(
    im_rgb: Image.Image, box: tuple[int, int, int, int], in_bubble: bool
) -> tuple[str, str]:
    """Sample representative background hex and high-contrast text color for a region."""
    if not in_bubble:
        return "", ""
    x1, y1, x2, y2 = box
    crop = im_rgb.crop((x1, y1, x2, y2))
    cw, ch = crop.size
    if cw <= 0 or ch <= 0:
        return "#ffffff", "#111111"
    tw = max(1, min(16, cw))
    th = max(1, min(16, ch))
    data = crop.resize((tw, th), Image.Resampling.BILINEAR).tobytes()
    pixels: list[tuple[int, int, int, int]] = []
    for i in range(0, len(data) - 2, 3):
        r, g, b = data[i], data[i + 1], data[i + 2]
        lum = (r * 299 + g * 587 + b * 114) // 1000
        pixels.append((lum, r, g, b))
    if not pixels:
        return "#ffffff", "#111111"
    pixels.sort(key=lambda p: p[0])
    med_lum = pixels[len(pixels) // 2][0]
    if med_lum >= 128:
        pick = pixels[min(len(pixels) - 1, int(len(pixels) * 0.72))]
        return f"#{pick[1]:02x}{pick[2]:02x}{pick[3]:02x}", "#111111"
    pick = pixels[max(0, int(len(pixels) * 0.28))]
    return f"#{pick[1]:02x}{pick[2]:02x}{pick[3]:02x}", "#f5f5f5"


def compute_webtoon_slices(width: int, height: int) -> list[tuple[int, int]]:
    """Return ``[(y1, y2), ...]`` slices; only splits tall webtoons (``h / w > 3.5``)."""
    if width <= 0 or height <= 0:
        return []
    if height / float(width) <= 3.5:
        return [(0, height)]
    slice_h = max(width, int(round(width * 3.0)))
    overlap = max(64, int(round(slice_h * 0.2)))
    step = max(1, slice_h - overlap)
    slices: list[tuple[int, int]] = []
    y = 0
    while y < height:
        y2 = min(height, y + slice_h)
        slices.append((y, y2))
        if y2 >= height:
            break
        y += step
    if len(slices) >= 2 and (slices[-1][1] - slices[-1][0]) < int(slice_h * 0.7):
        prev_y1, _ = slices[-2]
        slices[-2] = (prev_y1, height)
        slices.pop()
    return slices


def dedupe_boxes(
    boxes: list[dict[str, Any]], iou_thr: float = 0.55
) -> list[dict[str, Any]]:
    """Suppress duplicate boxes produced by overlapping webtoon slices."""
    ordered = sorted(boxes, key=lambda item: -float(item.get("score", 0.0)))
    kept: list[dict[str, Any]] = []
    for cand in ordered:
        cbox = cand["box"]
        if all(_box_iou(cbox, k["box"]) < iou_thr for k in kept):
            kept.append(cand)
    return kept


def pair_texts_and_bubbles(
    text_items: list[dict[str, Any]],
    bubble_boxes: list[tuple[int, int, int, int]],
    img_w: int,
    img_h: int,
) -> list[dict[str, Any]]:
    """Normalize detector text regions, flag speech-bubble membership, and sort RTL."""
    if img_w <= 0 or img_h <= 0:
        return []
    deduped = dedupe_boxes(text_items, iou_thr=0.55)
    regions: list[dict[str, Any]] = []
    for item in deduped:
        x1, y1, x2, y2 = item["box"]
        x1 = max(0, min(img_w - 1, int(x1)))
        y1 = max(0, min(img_h - 1, int(y1)))
        x2 = max(x1 + 1, min(img_w, int(x2)))
        y2 = max(y1 + 1, min(img_h, int(y2)))
        bw, bh = x2 - x1, y2 - y1
        if bw < 10 or bh < 10:
            continue
        if bw > img_w * 0.85 and bh > img_h * 0.65:
            continue

        label_id = int(item.get("label", 2))
        in_bubble = label_id == 1
        if not in_bubble and bubble_boxes:
            cx = (x1 + x2) * 0.5
            cy = (y1 + y2) * 0.5
            for bx1, by1, bx2, by2 in bubble_boxes:
                if bx1 <= cx <= bx2 and by1 <= cy <= by2:
                    in_bubble = True
                    break

        x_pct = _clamp(x1 / img_w * 100.0, 0.0, 98.0)
        y_pct = _clamp(y1 / img_h * 100.0, 0.0, 98.0)
        w_pct = _clamp(bw / img_w * 100.0, 2.0, 100.0 - x_pct)
        h_pct = _clamp(bh / img_h * 100.0, 2.0, 100.0 - y_pct)
        regions.append(
            {
                "box": (x1, y1, x2, y2),
                "x": round(x_pct, 2),
                "y": round(y_pct, 2),
                "w": round(w_pct, 2),
                "h": round(h_pct, 2),
                "in_bubble": in_bubble,
                "vertical": bool(bh > bw * 1.12),
                "score": float(item.get("score", 0.0)),
            }
        )
    regions.sort(key=lambda r: (round(r["y"] / 12.0), -r["x"]))
    return regions


# ---------------------------------------------------------------------------
# Stateful ONNX model manager + lazy session lifecycle
# ---------------------------------------------------------------------------


class OnnxMangaOcr:
    """Manages built-in & downloadable ONNX models, lazy CPU sessions, and idle eviction."""

    def __init__(
        self,
        models_dir: Path,
        *,
        builtin_dir: Path | None = None,
        idle_unload_sec: float = DEFAULT_IDLE_UNLOAD_SEC,
    ) -> None:
        self.models_dir = Path(models_dir)
        self.builtin_dir = Path(builtin_dir) if builtin_dir else None
        self.idle_unload_sec = float(idle_unload_sec)
        self._lock = threading.Lock()
        self._last_used = 0.0

        self._det_sess: Any = None
        self._det_input_names: tuple[str, str] = ("images", "orig_target_sizes")

        self._charspot_sess: Any = None
        self._charspot_loaded_tier = ""
        self._charspot_budget = 256
        self._charspot_vocab: list[str] = []
        self._charspot_rej_id: int | None = None
        self._charspot_mark_ids: tuple[int, ...] = ()

        self._ppocr_sess: Any = None
        self._ppocr_input_name = "x"
        self._ppocr_dict: list[str] = []

        self._lama_sess: Any = None
        self._lama_input_names: tuple[str, str] = ("image", "mask")

        self._dl_lock = asyncio.Lock()
        self._dl_state: dict[str, Any] = {
            "active": False,
            "progress": 0,
            "current_file": "",
            "downloaded_bytes": 0,
            "total_bytes": 0,
            "error": "",
        }

    def _user_path(self, spec: ModelFileSpec) -> Path:
        return self.models_dir / spec.rel_path

    def _candidate_paths(self, spec: ModelFileSpec) -> list[tuple[Path, bool]]:
        """Return candidate ``(path, is_builtin)`` locations in priority order."""
        cands: list[tuple[Path, bool]] = [(self.models_dir / spec.rel_path, False)]
        # Backward compatibility with previous single-tier charspot/ directory
        if spec.group == "charspot_small":
            cands.append((self.models_dir / "charspot" / spec.filename, False))
        if self.builtin_dir is not None:
            cands.append((self.builtin_dir / spec.rel_path, True))
        return cands

    def _resolve_file(self, spec: ModelFileSpec) -> tuple[Path | None, bool]:
        for path, is_builtin in self._candidate_paths(spec):
            if path.is_file() and path.stat().st_size > 0:
                return path, is_builtin
        return None, False

    def _group_specs(self, group: str) -> list[ModelFileSpec]:
        return [s for s in MODEL_SPECS if s.group == group]

    def _group_source_flags(self, group: str) -> tuple[bool, bool, bool]:
        """Return ``(ready, from_builtin, user_downloaded)``."""
        all_ready = True
        any_builtin = False
        all_user = True
        for spec in self._group_specs(group):
            resolved, is_builtin = self._resolve_file(spec)
            if resolved is None:
                all_ready = False
                all_user = False
            elif is_builtin:
                any_builtin = True
                all_user = False
        return all_ready, (all_ready and any_builtin), (all_ready and all_user)

    def _group_ready(self, group: str) -> bool:
        return self._group_source_flags(group)[0]

    def _group_loaded(self, group: str) -> bool:
        if group == "detector":
            return self._det_sess is not None
        if group == "charspot_nano":
            return self._charspot_sess is not None and self._charspot_loaded_tier == "nano"
        if group == "charspot_small":
            return self._charspot_sess is not None and self._charspot_loaded_tier == "small"
        if group == "ppocrv5":
            return self._ppocr_sess is not None
        if group == "lama":
            return self._lama_sess is not None
        return False

    def resolve_charspot_tier(self, requested: str = "auto") -> str:
        tier = requested.strip().lower() if requested else "auto"
        if tier == "small":
            return "small"
        if tier == "nano":
            return "nano"
        if self._group_ready("charspot_small"):
            return "small"
        if self._group_ready("charspot_nano"):
            return "nano"
        return "nano"

    def is_lama_ready(self) -> bool:
        return bool(runtime_available() and self._group_ready("lama"))

    def get_status(self, mode: str = "auto", charspot_tier: str = "auto") -> dict[str, Any]:
        norm_mode = mode.strip().lower() if mode else "auto"
        if norm_mode not in VALID_ONNX_MODES:
            norm_mode = "auto"
        norm_tier = charspot_tier.strip().lower() if charspot_tier else "auto"
        if norm_tier not in VALID_CHARSPOT_TIERS:
            norm_tier = "auto"

        req_groups = set(required_groups_for_mode(norm_mode, norm_tier))
        groups: dict[str, dict[str, Any]] = {}
        for g in MODEL_GROUPS:
            specs = self._group_specs(g)
            total_bytes = sum(s.size for s in specs)
            ready, is_builtin, user_dl = self._group_source_flags(g)
            groups[g] = {
                "key": g,
                "label": GROUP_META[g]["label"],
                "detail": GROUP_META[g]["detail"],
                "ready": ready,
                "builtin": is_builtin,
                "user_downloaded": user_dl,
                "loaded": self._group_loaded(g),
                "required_for_mode": g in req_groups,
                "optional": g in ("charspot_small", "lama"),
                "size_mb": round(total_bytes / (1024 * 1024), 1),
            }

        det_ok = groups["detector"]["ready"]
        ja_ok = (
            groups["charspot_small"]["ready"]
            if norm_tier == "small"
            else (
                groups["charspot_nano"]["ready"]
                if norm_tier == "nano"
                else (groups["charspot_small"]["ready"] or groups["charspot_nano"]["ready"])
            )
        )
        multi_ok = groups["ppocrv5"]["ready"]
        if norm_mode == "ja":
            overall_ready = det_ok and ja_ok
        elif norm_mode == "multi":
            overall_ready = det_ok and multi_ok
        else:
            overall_ready = det_ok and (ja_ok or multi_ok)

        return {
            "runtime_available": runtime_available(),
            "mode": norm_mode,
            "charspot_tier": norm_tier,
            "effective_charspot": self.resolve_charspot_tier(norm_tier),
            "ready": overall_ready,
            "lama_ready": groups["lama"]["ready"],
            "models_dir": str(self.models_dir),
            "builtin_dir": str(self.builtin_dir) if self.builtin_dir else "",
            "groups": groups,
            "download": dict(self._dl_state),
        }

    def is_ready_for_mode(self, mode: str = "auto", charspot_tier: str = "auto") -> bool:
        return bool(runtime_available() and self.get_status(mode, charspot_tier)["ready"])

    def _make_session_options(self) -> Any:
        import onnxruntime as ort

        so = ort.SessionOptions()
        so.log_severity_level = 3
        so.intra_op_num_threads = min(2, max(1, os.cpu_count() or 1))
        so.inter_op_num_threads = 1
        so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        so.add_session_config_entry("session.force_spinning_stop", "1")
        return so

    def _ensure_detector(self) -> Any:
        if self._det_sess is not None:
            return self._det_sess
        import onnxruntime as ort

        spec = self._group_specs("detector")[0]
        model_path, _ = self._resolve_file(spec)
        if model_path is None:
            raise ValueError(
                "尚未找到 ONNX 气泡检测模型，请前往「管理中心 → 翻译与日志」下载。"
            )
        sess = ort.InferenceSession(
            str(model_path),
            sess_options=self._make_session_options(),
            providers=["CPUExecutionProvider"],
        )
        in_names = [inp.name for inp in sess.get_inputs()]
        img_name = in_names[0] if in_names else "images"
        size_name = in_names[1] if len(in_names) > 1 else "orig_target_sizes"
        self._det_input_names = (img_name, size_name)
        self._det_sess = sess
        return sess

    def _ensure_charspot(self, tier: str = "auto") -> Any:
        target = self.resolve_charspot_tier(tier)
        if self._charspot_sess is not None and self._charspot_loaded_tier == target:
            return self._charspot_sess
        import onnxruntime as ort

        group = "charspot_small" if target == "small" else "charspot_nano"
        specs = {s.filename: s for s in self._group_specs(group)}
        model_path, _ = self._resolve_file(specs["model.onnx"])
        cfg_path, _ = self._resolve_file(specs["config.json"])
        vocab_path, _ = self._resolve_file(specs["vocab.json"])
        if not (model_path and cfg_path and vocab_path):
            label = "CharSpot v2-small" if target == "small" else "CharSpot v2-nano"
            raise ValueError(
                f"尚未找到日漫 OCR 模型（{label}），请前往「管理中心 → 翻译与日志」下载。"
            )
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        self._charspot_budget = int(cfg.get("input", {}).get("budget_cells", 256))
        self._charspot_vocab = charspot_load_vocab(vocab_path, int(cfg.get("n_cls", 6818)))
        self._charspot_rej_id = cfg.get("rej_id")
        self._charspot_mark_ids = tuple(int(x) for x in cfg.get("mark_ids", ()))
        self._charspot_sess = ort.InferenceSession(
            str(model_path),
            sess_options=self._make_session_options(),
            providers=["CPUExecutionProvider"],
        )
        self._charspot_loaded_tier = target
        return self._charspot_sess

    def _ensure_ppocr(self) -> Any:
        if self._ppocr_sess is not None:
            return self._ppocr_sess
        import onnxruntime as ort

        specs = {s.filename: s for s in self._group_specs("ppocrv5")}
        model_path, _ = self._resolve_file(specs["inference.onnx"])
        yml_path, _ = self._resolve_file(specs["inference.yml"])
        if not (model_path and yml_path):
            raise ValueError(
                "尚未找到多语 OCR 模型（PP-OCRv5 mobile），请前往「管理中心 → 翻译与日志」下载。"
            )
        self._ppocr_dict = parse_ppocr_yaml_dict(yml_path)
        if not self._ppocr_dict:
            raise RuntimeError("PP-OCRv5 字典解析失败，请重新下载模型。")
        sess = ort.InferenceSession(
            str(model_path),
            sess_options=self._make_session_options(),
            providers=["CPUExecutionProvider"],
        )
        in_names = [inp.name for inp in sess.get_inputs()]
        self._ppocr_input_name = in_names[0] if in_names else "x"
        self._ppocr_sess = sess
        return sess

    def _ensure_lama(self) -> Any:
        if self._lama_sess is not None:
            return self._lama_sess
        import onnxruntime as ort

        spec = self._group_specs("lama")[0]
        model_path, _ = self._resolve_file(spec)
        if model_path is None:
            raise ValueError(
                "尚未下载 LaMa 背景擦字模型（约 206 MB），请前往「管理中心 → 翻译与日志」下载。"
            )
        sess = ort.InferenceSession(
            str(model_path),
            sess_options=self._make_session_options(),
            providers=["CPUExecutionProvider"],
        )
        in_names = [inp.name for inp in sess.get_inputs()]
        img_name = in_names[0] if in_names else "image"
        mask_name = in_names[1] if len(in_names) > 1 else "mask"
        self._lama_input_names = (img_name, mask_name)
        self._lama_sess = sess
        return sess

    def unload_lama(self) -> bool:
        """Release ONLY the LaMa session immediately after batch baking finishes."""
        with self._lock:
            had = self._lama_sess is not None
            self._lama_sess = None
        if had:
            gc.collect()
            logger.info("Unloaded LaMa ONNX session to free memory.")
        return had

    def unload(self) -> bool:
        """Release all loaded ONNX Runtime sessions and reclaim memory."""
        with self._lock:
            had = any(
                x is not None
                for x in (
                    self._det_sess,
                    self._charspot_sess,
                    self._ppocr_sess,
                    self._lama_sess,
                )
            )
            self._det_sess = None
            self._charspot_sess = None
            self._charspot_loaded_tier = ""
            self._charspot_vocab = []
            self._ppocr_sess = None
            self._ppocr_dict = []
            self._lama_sess = None
            self._last_used = 0.0
        if had:
            gc.collect()
            logger.info("Unloaded idle ONNX sessions to free memory.")
        return had

    def maybe_unload_idle(self, idle_sec: float | None = None) -> bool:
        threshold = self.idle_unload_sec if idle_sec is None else float(idle_sec)
        last = self._last_used
        if last <= 0.0:
            return False
        if (time.monotonic() - last) >= threshold:
            return self.unload()
        return False

    def _detect_single(
        self, im_rgb: Image.Image, conf_thr: float = 0.30
    ) -> tuple[list[dict[str, Any]], list[tuple[int, int, int, int]]]:
        import numpy as np

        sess = self._ensure_detector()
        img_name, size_name = self._det_input_names
        w, h = im_rgb.size
        resized = im_rgb.resize((640, 640), Image.Resampling.BILINEAR)
        arr = np.asarray(resized, dtype=np.float32) / 255.0
        im_data = np.ascontiguousarray(arr.transpose(2, 0, 1))[np.newaxis, ...]
        orig_size = np.array([[w, h]], dtype=np.int64)
        outputs = sess.run(None, {img_name: im_data, size_name: orig_size})
        labels, boxes, scores = outputs[:3]
        if labels.ndim == 2 and labels.shape[0] == 1:
            labels = labels[0]
        if scores.ndim == 2 and scores.shape[0] == 1:
            scores = scores[0]
        if boxes.ndim == 3 and boxes.shape[0] == 1:
            boxes = boxes[0]

        bubbles: list[tuple[int, int, int, int]] = []
        texts: list[dict[str, Any]] = []
        for lab, box, scr in zip(labels, boxes, scores):
            fscore = float(scr)
            if fscore < conf_thr:
                continue
            x1, y1, x2, y2 = (int(v) for v in box)
            lid = int(lab)
            if lid == 0:
                bubbles.append((x1, y1, x2, y2))
            elif lid in (1, 2):
                texts.append({"box": (x1, y1, x2, y2), "label": lid, "score": fscore})
        return texts, bubbles

    def detect_regions(self, im_rgb: Image.Image) -> list[dict[str, Any]]:
        """Detect speech bubbles and text regions (decoupled from recognition)."""
        img_w, img_h = im_rgb.size
        if img_w < 32 or img_h < 32:
            return []
        slices = compute_webtoon_slices(img_w, img_h)
        all_texts: list[dict[str, Any]] = []
        all_bubbles: list[tuple[int, int, int, int]] = []
        for y1, y2 in slices:
            sub = im_rgb if (y1 == 0 and y2 == img_h) else im_rgb.crop((0, y1, img_w, y2))
            texts, bubbles = self._detect_single(sub)
            for item in texts:
                bx1, by1, bx2, by2 = item["box"]
                all_texts.append(
                    {
                        "box": (bx1, by1 + y1, bx2, by2 + y1),
                        "label": item["label"],
                        "score": item["score"],
                    }
                )
            for bx1, by1, bx2, by2 in bubbles:
                all_bubbles.append((bx1, by1 + y1, bx2, by2 + y1))
        return pair_texts_and_bubbles(all_texts, all_bubbles, img_w, img_h)

    def _recognize_charspot(
        self, crop_rgb: Image.Image, tier: str = "auto"
    ) -> tuple[str, float]:
        import numpy as np

        sess = self._ensure_charspot(tier)
        x, _fx_fy = charspot_preprocess(crop_rgb, budget=self._charspot_budget)
        inp_name = sess.get_inputs()[0].name
        boxes, scores, ids, order = sess.run(
            None, {inp_name: x[np.newaxis, ...].astype(np.float32)}
        )
        return charspot_decode_result(
            order,
            ids,
            boxes,
            scores,
            self._charspot_vocab,
            rej_id=self._charspot_rej_id,
            mark_ids=self._charspot_mark_ids,
        )

    def _recognize_ppocr(self, crop_rgb: Image.Image) -> tuple[str, float]:
        sess = self._ensure_ppocr()
        strips = split_horizontal_lines(crop_rgb)
        parts: list[str] = []
        confs: list[float] = []
        for strip in strips:
            tensor = ppocr_preprocess_line(strip, target_h=48, max_w=2048)
            outputs = sess.run(None, {self._ppocr_input_name: tensor})
            txt, conf = ppocr_ctc_decode(outputs[0], self._ppocr_dict)
            if txt:
                parts.append(txt)
                confs.append(conf)
        if not parts:
            return "", 0.0
        joined = parts[0]
        for nxt in parts[1:]:
            if _CJK_RE.search(joined[-1]) and _CJK_RE.search(nxt[0]):
                joined += nxt
            else:
                joined += " " + nxt
        return joined.strip(), sum(confs) / max(1, len(confs))

    def recognize_regions(
        self,
        im_rgb: Image.Image,
        regions: list[dict[str, Any]],
        mode: str = "auto",
        charspot_tier: str = "auto",
    ) -> list[dict[str, Any]]:
        """Recognize text inside detected regions (swappable independently of detector)."""
        img_w, img_h = im_rgb.size
        norm_mode = mode.strip().lower() if mode else "auto"
        if norm_mode not in VALID_ONNX_MODES:
            norm_mode = "auto"
        norm_tier = charspot_tier.strip().lower() if charspot_tier else "auto"
        if norm_tier not in VALID_CHARSPOT_TIERS:
            norm_tier = "auto"

        if norm_tier == "small":
            has_ja = self._group_ready("charspot_small")
        elif norm_tier == "nano":
            has_ja = self._group_ready("charspot_nano")
        else:
            has_ja = self._group_ready("charspot_small") or self._group_ready("charspot_nano")
        has_multi = self._group_ready("ppocrv5")

        if norm_mode == "ja" and not has_ja:
            raise ValueError(
                "尚未找到所选日漫 OCR 模型，请前往「管理中心 → 翻译与日志」下载或切换为自动/内置版。"
            )
        if norm_mode == "multi" and not has_multi:
            raise ValueError(
                "尚未找到多语 OCR 模型（PP-OCRv5 mobile），请前往「管理中心 → 翻译与日志」下载。"
            )
        if norm_mode == "auto" and not (has_ja or has_multi):
            raise ValueError(
                "尚未找到 ONNX 识别模型，请前往「管理中心 → 翻译与日志」下载后再使用。"
            )

        blocks: list[dict[str, Any]] = []
        for region in regions:
            x1, y1, x2, y2 = region["box"]
            cx1 = max(0, x1 - 4)
            cy1 = max(0, y1 - 4)
            cx2 = min(img_w, x2 + 4)
            cy2 = min(img_h, y2 + 4)
            crop = im_rgb.crop((cx1, cy1, cx2, cy2))
            cw, ch = crop.size
            if cw < 8 or ch < 8:
                continue

            text = ""
            conf = 0.0
            if norm_mode == "ja":
                text, conf = self._recognize_charspot(crop, norm_tier)
            elif norm_mode == "multi":
                text, conf = self._recognize_ppocr(crop)
            else:
                if has_ja and has_multi:
                    if ch > cw * 1.12:
                        text, conf = self._recognize_charspot(crop, norm_tier)
                        if not text or conf < 0.32:
                            t2, c2 = self._recognize_ppocr(crop)
                            if t2 and (not text or c2 > conf + 0.15):
                                text, conf = t2, c2
                    elif cw > ch * 1.6:
                        text, conf = self._recognize_ppocr(crop)
                        if not text or conf < 0.60 or _KANA_RE.search(text):
                            t2, c2 = self._recognize_charspot(crop, norm_tier)
                            if t2 and (
                                not text
                                or _KANA_RE.search(t2)
                                or c2 > conf + 0.08
                            ):
                                text, conf = t2, c2
                    else:
                        text, conf = self._recognize_charspot(crop, norm_tier)
                        if not text or (text.isascii() and conf < 0.72):
                            t2, c2 = self._recognize_ppocr(crop)
                            if t2 and (not text or c2 > conf + 0.10):
                                text, conf = t2, c2
                elif has_ja:
                    text, conf = self._recognize_charspot(crop, norm_tier)
                else:
                    text, conf = self._recognize_ppocr(crop)

            if _is_garbage_text(text):
                continue
            bg_hex, fg_hex = sample_bubble_colors(
                im_rgb, (x1, y1, x2, y2), bool(region["in_bubble"])
            )
            blocks.append(
                {
                    "x": region["x"],
                    "y": region["y"],
                    "w": region["w"],
                    "h": region["h"],
                    "orig": text,
                    "trans": "",
                    "in_bubble": bool(region["in_bubble"]),
                    "bg": bg_hex,
                    "fg": fg_hex,
                    "vertical": bool(region["vertical"]),
                }
            )
        return blocks

    def run_ocr(
        self, image_bytes: bytes, mode: str = "auto", charspot_tier: str = "auto"
    ) -> list[dict[str, Any]]:
        """Run RT-DETR-v2 detection + CharSpot / PP-OCRv5 recognition on a comic page."""
        if not runtime_available():
            raise ValueError(
                "未安装 ONNX Runtime 运行库（onnxruntime / numpy），请检查容器环境。"
            )
        with self._lock:
            with Image.open(io.BytesIO(image_bytes)) as raw_im:
                im_rgb = ImageOps.exif_transpose(raw_im).convert("RGB")
                regions = self.detect_regions(im_rgb)
                blocks = self.recognize_regions(im_rgb, regions, mode, charspot_tier)
                self._last_used = time.monotonic()
                return blocks

    def _inpaint_lama_single(
        self, im_rgb: Image.Image, mask_l: Image.Image, max_side: int = 2048
    ) -> Image.Image:
        """Run full-page (or slice) LaMa ONNX inference and composite masked region onto original."""
        import numpy as np

        if mask_l.getbbox() is None:
            return im_rgb

        sess = self._ensure_lama()
        img_name, mask_name = self._lama_input_names
        orig_w, orig_h = im_rgb.size

        longest = max(orig_w, orig_h)
        if longest > max_side:
            scale = max_side / float(longest)
            work_w = max(8, int(round(orig_w * scale)))
            work_h = max(8, int(round(orig_h * scale)))
            work_im = im_rgb.resize((work_w, work_h), Image.Resampling.BILINEAR)
            work_mask = mask_l.resize((work_w, work_h), Image.Resampling.NEAREST)
        else:
            work_w, work_h = orig_w, orig_h
            work_im = im_rgb
            work_mask = mask_l

        arr_img = np.asarray(work_im, dtype=np.float32) / 255.0
        arr_mask = (np.asarray(work_mask, dtype=np.float32) > 0).astype(np.float32)

        pad_img, h0, w0 = lama_pad_to_multiple(arr_img, 8)
        pad_mask, _, _ = lama_pad_to_multiple(arr_mask, 8)

        img_tensor = np.ascontiguousarray(pad_img.transpose(2, 0, 1))[np.newaxis, ...]
        mask_tensor = np.ascontiguousarray(pad_mask)[np.newaxis, np.newaxis, ...]

        outputs = sess.run(None, {img_name: img_tensor, mask_name: mask_tensor})
        pred = outputs[0][0]
        if pred.ndim == 3 and pred.shape[0] == 3:
            pred = pred.transpose(1, 2, 0)
        # Handle models returning [0, 255] or [0, 1]
        if float(pred.max()) <= 1.5:
            pred = pred * 255.0
        pred_u8 = np.clip(pred[:h0, :w0], 0, 255).astype(np.uint8)
        inpainted = Image.fromarray(pred_u8, mode="RGB")
        if inpainted.size != (orig_w, orig_h):
            inpainted = inpainted.resize((orig_w, orig_h), Image.Resampling.BILINEAR)

        # Composite ONLY the masked area (soft 2px feather) so unmasked art stays 100% lossless
        feather = mask_l.filter(ImageFilter.GaussianBlur(radius=1.5))
        return Image.composite(inpainted, im_rgb, feather)

    def inpaint_lama(
        self, im_rgb: Image.Image, mask_l: Image.Image, max_side: int = 2048
    ) -> Image.Image:
        """Full-page LaMa background erasure (auto-slices only tall webtoons)."""
        if not runtime_available():
            raise ValueError("未安装 ONNX Runtime 运行库，无法执行 LaMa 擦字。")
        if mask_l.getbbox() is None:
            return im_rgb
        with self._lock:
            rgb = im_rgb.convert("RGB")
            mask = mask_l.convert("L")
            if mask.size != rgb.size:
                mask = mask.resize(rgb.size, Image.Resampling.NEAREST)
            w, h = rgb.size
            slices = compute_webtoon_slices(w, h)
            if len(slices) <= 1:
                out = self._inpaint_lama_single(rgb, mask, max_side=max_side)
                self._last_used = time.monotonic()
                return out

            canvas = rgb.copy()
            for y1, y2 in slices:
                sub_mask = mask.crop((0, y1, w, y2))
                if sub_mask.getbbox() is None:
                    continue
                sub_rgb = canvas.crop((0, y1, w, y2))
                inpainted_slice = self._inpaint_lama_single(sub_rgb, sub_mask, max_side=max_side)
                canvas.paste(inpainted_slice, (0, y1))
            self._last_used = time.monotonic()
            return canvas

    def _is_verified_present_in_user_dir(self, spec: ModelFileSpec) -> bool:
        p = self._user_path(spec)
        if not p.is_file():
            return False
        st = p.stat()
        return st.st_size > 0 and (not spec.size or st.st_size == spec.size)

    async def download_models(
        self,
        session: aiohttp.ClientSession,
        groups: list[str] | None = None,
        hf_endpoint: str = "",
    ) -> dict[str, Any]:
        """Download and SHA-256 verify requested model groups into writable ``models_dir``."""
        endpoint = normalize_hf_endpoint(hf_endpoint)
        target_groups = [g for g in (groups or list(MODEL_GROUPS)) if g in MODEL_GROUPS]
        if not target_groups:
            raise ValueError("未指定有效的模型分组。")

        if self._dl_lock.locked():
            raise ValueError("模型下载任务正在进行中，请稍候。")

        async with self._dl_lock:
            specs = [s for s in MODEL_SPECS if s.group in target_groups]
            pending = [
                s
                for s in specs
                if not self._is_verified_present_in_user_dir(s)
                and self._resolve_file(s)[0] is None
            ]
            # If user explicitly requested an upgrade/re-verify that isn't built-in, check user dir
            if not pending:
                pending = [
                    s
                    for s in specs
                    if not self._is_verified_present_in_user_dir(s)
                    and not self._resolve_file(s)[1]
                ]
            total_bytes = sum(s.size for s in pending)
            downloaded = 0
            self._dl_state = {
                "active": True,
                "progress": 0 if total_bytes > 0 else 100,
                "current_file": "",
                "downloaded_bytes": 0,
                "total_bytes": total_bytes,
                "error": "",
            }
            try:
                timeout = aiohttp.ClientTimeout(total=900, sock_read=90)
                for spec in pending:
                    dest = self._user_path(spec)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    tmp = dest.with_suffix(dest.suffix + ".part")
                    url = f"{endpoint}/{spec.repo_id}/resolve/main/{spec.filename}"
                    self._dl_state["current_file"] = spec.rel_path
                    logger.info("Downloading ONNX model asset: %s", url)

                    hasher = hashlib.sha256()
                    file_bytes = 0
                    async with session.get(url, timeout=timeout, allow_redirects=True) as resp:
                        if resp.status >= 400:
                            raise RuntimeError(
                                f"下载 {spec.filename} 失败（HTTP {resp.status}），可尝试切换镜像地址。"
                            )
                        with tmp.open("wb") as fh:
                            async for chunk in resp.content.iter_chunked(128 * 1024):
                                fh.write(chunk)
                                hasher.update(chunk)
                                n = len(chunk)
                                file_bytes += n
                                downloaded += n
                                pct = (
                                    min(99, int(downloaded * 100 / total_bytes))
                                    if total_bytes > 0
                                    else 50
                                )
                                self._dl_state["downloaded_bytes"] = downloaded
                                self._dl_state["progress"] = pct

                    if file_bytes <= 0:
                        tmp.unlink(missing_ok=True)
                        raise RuntimeError(f"下载的 {spec.filename} 文件为空。")
                    if spec.sha256 and hasher.hexdigest().lower() != spec.sha256.lower():
                        tmp.unlink(missing_ok=True)
                        raise RuntimeError(f"{spec.filename} SHA-256 校验失败，请重试下载。")
                    os.replace(tmp, dest)

                self._dl_state.update(
                    {
                        "active": False,
                        "progress": 100,
                        "current_file": "",
                        "downloaded_bytes": total_bytes,
                        "total_bytes": total_bytes,
                        "error": "",
                    }
                )
            except Exception as exc:
                self._dl_state.update(
                    {
                        "active": False,
                        "current_file": "",
                        "error": str(exc)[:200] or "模型下载失败。",
                    }
                )
                logger.warning("ONNX model download failed: %s", exc)
                raise

        return self.get_status()

    def delete_models(self, groups: list[str] | None = None) -> dict[str, Any]:
        """Unload sessions and delete user-downloaded ONNX model files (never built-in)."""
        self.unload()
        targets = [g for g in (groups or list(MODEL_GROUPS)) if g in MODEL_GROUPS]
        for g in targets:
            folder = self.models_dir / g
            if folder.exists():
                shutil.rmtree(folder, ignore_errors=True)
            if g == "charspot_small":
                legacy = self.models_dir / "charspot"
                if legacy.exists():
                    shutil.rmtree(legacy, ignore_errors=True)
        self._dl_state = {
            "active": False,
            "progress": 0,
            "current_file": "",
            "downloaded_bytes": 0,
            "total_bytes": 0,
            "error": "",
        }
        return self.get_status()
