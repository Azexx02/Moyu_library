"""Multi-engine comic translation: local OCR + MT API, manga-image-translator, and Vision LLM."""

from __future__ import annotations

import asyncio
import base64
from collections import deque
import hashlib
import io
import ipaddress
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web
from PIL import Image, ImageDraw, ImageFilter, ImageOps

from moyu.accounts import fail
from moyu.config import Config
from moyu.db import Database
from moyu.library import Library

logger = logging.getLogger("moyu.translate")

VALID_ENGINES = ("ocr_mt", "manga_translator", "vision_llm")
VALID_MT_PROVIDERS = ("deeplx", "deepl", "libretranslate", "baidu", "google", "openai_text")

_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)
_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")
_HAS_CONTENT_RE = re.compile(r"[A-Za-z0-9\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")
_OCR_LANG_RE = re.compile(r"^[A-Za-z0-9_+-]{2,64}$")
_NEWLINES_RE = re.compile(r"[\r\n]+")
_GARBAGE_ONLY_RE = re.compile(
    r"""^[\s\W_0-9|lI!¡\-—–_=~`'":;.,/\\()\[\]{}<>*+#@^]+$"""
)
_NOISY_SINGLE_CHARS = frozenset("一二三ノヽゝー丨亅丶丿乙口ロハニトメソンくへつしいlI|1")


def _is_garbage_ocr_text(text: str, avg_conf: float, in_bubble: bool) -> bool:
    cleaned = text.strip()
    if not cleaned:
        return True
    if _GARBAGE_ONLY_RE.match(cleaned):
        return True
    if len(cleaned) == 1 and cleaned in _NOISY_SINGLE_CHARS and avg_conf < 78.0:
        return True
    min_avg = 52.0 if in_bubble else 64.0
    if avg_conf < min_avg:
        return True
    if not in_bubble and len(cleaned) == 1 and not _CJK_RE.search(cleaned):
        return True
    return False

_MT_MIN_INTERVAL: dict[str, float] = {
    "deeplx": 1.1,
    "google": 0.6,
    "baidu": 1.05,
    "libretranslate": 0.3,
    "deepl": 0.2,
    "openai_text": 0.2,
}


def _normalize_single_line(text: str) -> str:
    return _NEWLINES_RE.sub(" ", text).strip()


def _chunk_lines(texts: list[str], max_chars: int = 1200) -> list[list[str]]:
    chunks: list[list[str]] = []
    current: list[str] = []
    cur_len = 0
    for raw in texts:
        line = _normalize_single_line(raw)
        add_len = len(line) + (1 if current else 0)
        if current and cur_len + add_len > max_chars:
            chunks.append(current)
            current = [line]
            cur_len = len(line)
        else:
            current.append(line)
            cur_len += add_len
    if current:
        chunks.append(current)
    return chunks


def _split_translated_lines(translated_text: str, expected_count: int) -> list[str] | None:
    cleaned = translated_text.strip("\r\n")
    lines = cleaned.split("\n")
    if len(lines) == expected_count:
        return [s.strip() for s in lines]
    non_empty = [s.strip() for s in lines if s.strip()]
    if len(non_empty) == expected_count:
        return non_empty
    return None


def _clamp(value: float, low: float = 0.0, high: float = 100.0) -> float:
    return max(low, min(high, value))


def _validate_http_url(url: str, label: str = "API 地址") -> str:
    cleaned = url.strip()
    if not cleaned:
        return ""
    if any(ord(ch) < 32 or ch.isspace() for ch in cleaned):
        raise ValueError(f"{label}不能包含空格或控制字符。")
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"{label}必须以 http:// 或 https:// 开头。")
    if parsed.username or parsed.password:
        raise ValueError(f"{label}不能包含内嵌账号密码。")
    try:
        ip = ipaddress.ip_address(parsed.hostname)
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
            raise ValueError(f"{label}不允许指向链路本地或特殊地址。")
    except ValueError as exc:
        if "不允许" in str(exc):
            raise
    if len(cleaned) > 300:
        raise ValueError(f"{label}超出长度限制。")
    return cleaned


def map_target_lang(target_lang: str, provider: str) -> str:
    """Map human-readable target language names to provider-specific codes."""
    raw = target_lang.strip().lower()
    if "繁" in raw or raw in ("zh-tw", "zh-hk", "cht", "zh-hant"):
        family = "zh-hant"
    elif "中" in raw or raw in ("zh", "zh-cn", "chs", "zh-hans", "cn"):
        family = "zh-hans"
    elif "英" in raw or raw.startswith("en"):
        family = "en"
    elif "日" in raw or raw.startswith("ja") or raw == "jp":
        family = "ja"
    elif "韩" in raw or "韓" in raw or raw.startswith("ko") or raw == "kr":
        family = "ko"
    else:
        return target_lang.strip()

    mapping: dict[str, dict[str, str]] = {
        "deepl": {"zh-hans": "ZH-HANS", "zh-hant": "ZH-HANT", "en": "EN", "ja": "JA", "ko": "KO"},
        "deeplx": {"zh-hans": "ZH", "zh-hant": "ZH-HANT", "en": "EN", "ja": "JA", "ko": "KO"},
        "libretranslate": {"zh-hans": "zh", "zh-hant": "zt", "en": "en", "ja": "ja", "ko": "ko"},
        "baidu": {"zh-hans": "zh", "zh-hant": "cht", "en": "en", "ja": "jp", "ko": "kor"},
        "google": {"zh-hans": "zh-CN", "zh-hant": "zh-TW", "en": "en", "ja": "ja", "ko": "ko"},
        "manga_translator": {"zh-hans": "CHS", "zh-hant": "CHT", "en": "ENG", "ja": "JPN", "ko": "KOR"},
    }
    return mapping.get(provider, {}).get(family, target_lang.strip())


@dataclass(frozen=True)
class TranslationConfig:
    engine: str
    ocr_lang: str
    mt_provider: str
    mt_base: str
    mt_key: str
    mt_app_id: str
    manga_base: str
    api_base: str
    api_key: str
    model: str
    target_lang: str

    @property
    def enabled(self) -> bool:
        if self.engine == "ocr_mt":
            if self.mt_provider == "google":
                return True
            if self.mt_provider == "deepl":
                return bool(self.mt_key)
            if self.mt_provider == "baidu":
                return bool(self.mt_app_id and self.mt_key)
            if self.mt_provider == "openai_text":
                return bool((self.mt_base or self.api_base) and self.model)
            return bool(self.mt_base)
        if self.engine == "manga_translator":
            return bool(self.manga_base)
        return bool(self.api_base and self.api_key and self.model)


def prepare_image_for_vision(raw: bytes, max_dim: int = 1600) -> tuple[str, str]:
    """Resize comic page image if needed and return ``(base64_data, mime_type)``."""
    with Image.open(io.BytesIO(raw)) as im:
        im = ImageOps.exif_transpose(im).convert("RGB")
        if max(im.width, im.height) > max_dim:
            im.thumbnail((max_dim, max_dim))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=85)
    return base64.b64encode(buf.getvalue()).decode("ascii"), "image/jpeg"


def _join_tokens(tokens: list[str]) -> str:
    if not tokens:
        return ""
    out = tokens[0]
    for nxt in tokens[1:]:
        if _CJK_RE.search(out[-1]) and _CJK_RE.search(nxt[0]):
            out += nxt
        else:
            out += " " + nxt
    return out.strip()


def _bbox_iou(a: dict[str, Any], b: dict[str, Any]) -> float:
    ax1, ay1 = float(a["x"]), float(a["y"])
    ax2, ay2 = ax1 + float(a["w"]), ay1 + float(a["h"])
    bx1, by1 = float(b["x"]), float(b["y"])
    bx2, by2 = bx1 + float(b["w"]), by1 + float(b["h"])
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    if inter <= 0.0:
        return 0.0
    union = max(0.0, ax2 - ax1) * max(0.0, ay2 - ay1) + max(0.0, bx2 - bx1) * max(0.0, by2 - by1) - inter
    return inter / union if union > 0.0 else 0.0


def _order_cluster_tokens(tokens: list[dict[str, Any]], cw: int, ch: int) -> list[str]:
    has_cjk = any(_CJK_RE.search(t["text"]) for t in tokens)
    is_vertical = False
    if has_cjk and len(tokens) > 1:
        if ch > cw * 1.15:
            is_vertical = True
        elif ch >= cw * 0.85:
            avg_w = sum(t["x2"] - t["x1"] for t in tokens) / len(tokens)
            avg_h = sum(t["y2"] - t["y1"] for t in tokens) / len(tokens)
            v_gaps: list[float] = []
            h_gaps: list[float] = []
            for a_idx, a in enumerate(tokens):
                acx = (a["x1"] + a["x2"]) / 2.0
                acy = (a["y1"] + a["y2"]) / 2.0
                for b in tokens[a_idx + 1 :]:
                    bcx = (b["x1"] + b["x2"]) / 2.0
                    bcy = (b["y1"] + b["y2"]) / 2.0
                    if abs(acx - bcx) <= avg_w * 0.45 and abs(acy - bcy) > abs(acx - bcx):
                        v_gaps.append(max(0.0, max(a["y1"], b["y1"]) - min(a["y2"], b["y2"])))
                    elif abs(acy - bcy) <= avg_h * 0.45 and abs(acx - bcx) > abs(acy - bcy):
                        h_gaps.append(max(0.0, max(a["x1"], b["x1"]) - min(a["x2"], b["x2"])))
            if v_gaps and not h_gaps:
                is_vertical = True
            elif v_gaps and h_gaps:
                is_vertical = (sum(v_gaps) / len(v_gaps)) <= (sum(h_gaps) / len(h_gaps))
    if is_vertical:
        avg_w = sum(t["x2"] - t["x1"] for t in tokens) / len(tokens)
        col_tol = max(12.0, avg_w * 0.7)
        cols: list[list[dict[str, Any]]] = []
        for tok in sorted(tokens, key=lambda t: -(t["x1"] + t["x2"]) / 2.0):
            cx = (tok["x1"] + tok["x2"]) / 2.0
            placed = False
            for col in cols:
                col_cx = sum((t["x1"] + t["x2"]) / 2.0 for t in col) / len(col)
                if abs(cx - col_cx) <= col_tol:
                    col.append(tok)
                    placed = True
                    break
            if not placed:
                cols.append([tok])
        ordered: list[str] = []
        for col in sorted(cols, key=lambda c: -sum((t["x1"] + t["x2"]) / 2.0 for t in c) / len(c)):
            ordered.extend(t["text"] for t in sorted(col, key=lambda t: (t["y1"], t["x1"])))
        return ordered

    avg_h = sum(t["y2"] - t["y1"] for t in tokens) / len(tokens)
    line_tol = max(10.0, avg_h * 0.6)
    lines: list[list[dict[str, Any]]] = []
    for tok in sorted(tokens, key=lambda t: (t["y1"] + t["y2"]) / 2.0):
        cy = (tok["y1"] + tok["y2"]) / 2.0
        placed = False
        for line in lines:
            line_cy = sum((t["y1"] + t["y2"]) / 2.0 for t in line) / len(line)
            if abs(cy - line_cy) <= line_tol:
                line.append(tok)
                placed = True
                break
        if not placed:
            lines.append([tok])
    ordered = []
    for line in sorted(lines, key=lambda ln: sum((t["y1"] + t["y2"]) / 2.0 for t in ln) / len(ln)):
        ordered.extend(t["text"] for t in sorted(line, key=lambda t: t["x1"]))
    return ordered


def parse_tesseract_tsv(
    tsv_text: str, img_w: int, img_h: int, min_conf: float = 58.0
) -> list[dict[str, Any]]:
    """Cluster Tesseract TSV tokens spatially into compact comic speech-bubble boxes."""
    if img_w <= 0 or img_h <= 0:
        return []
    lines = tsv_text.splitlines()
    if len(lines) < 2:
        return []

    img_area = float(img_w * img_h)
    max_side = float(max(img_w, img_h))
    clusters: list[dict[str, Any]] = []
    for row in lines[1:]:
        cols = row.split("\t")
        if len(cols) < 12:
            continue
        if cols[0] != "5":
            continue
        text = cols[11].strip()
        if not text or not _HAS_CONTENT_RE.search(text):
            continue
        try:
            conf = float(cols[10])
            left = int(cols[6])
            top = int(cols[7])
            width = int(cols[8])
            height = int(cols[9])
        except ValueError:
            continue
        if conf < min_conf or width < 4 or height < 4:
            continue
        if (
            width > img_w * 0.45
            or height > img_h * 0.45
            or float(width * height) > img_area * 0.12
        ):
            continue
        if len(text) == 1 and text.isascii() and conf < 70.0:
            continue

        tok = {
            "x1": left,
            "y1": top,
            "x2": left + width,
            "y2": top + height,
            "text": text,
            "conf": conf,
        }
        clusters.append(
            {
                "x1": left,
                "y1": top,
                "x2": left + width,
                "y2": top + height,
                "max_dim": float(max(width, height)),
                "tokens": [tok],
            }
        )

    # Spatial proximity clustering (ignores unreliable block_num/par_num fusion)
    changed = True
    while changed:
        changed = False
        i = 0
        while i < len(clusters):
            c1 = clusters[i]
            j = i + 1
            while j < len(clusters):
                c2 = clusters[j]
                dx = max(0, max(c1["x1"], c2["x1"]) - min(c1["x2"], c2["x2"]))
                dy = max(0, max(c1["y1"], c2["y1"]) - min(c1["y2"], c2["y2"]))
                u = max(14.0, min(max(c1["max_dim"], c2["max_dim"]), max_side * 0.04))
                if dx <= max(u * 1.4, img_w * 0.025) and dy <= max(u * 1.3, img_h * 0.025):
                    nx1 = min(c1["x1"], c2["x1"])
                    ny1 = min(c1["y1"], c2["y1"])
                    nx2 = max(c1["x2"], c2["x2"])
                    ny2 = max(c1["y2"], c2["y2"])
                    nw = nx2 - nx1
                    nh = ny2 - ny1
                    if (
                        nw <= img_w * 0.42
                        and nh <= img_h * 0.45
                        and float(nw * nh) <= img_area * 0.14
                    ):
                        c1["x1"], c1["y1"], c1["x2"], c1["y2"] = nx1, ny1, nx2, ny2
                        c1["max_dim"] = max(c1["max_dim"], c2["max_dim"])
                        c1["tokens"].extend(c2["tokens"])
                        clusters.pop(j)
                        changed = True
                        continue
                j += 1
            i += 1

    blocks: list[dict[str, Any]] = []
    for grp in clusters:
        cw = grp["x2"] - grp["x1"]
        ch = grp["y2"] - grp["y1"]
        orig = _join_tokens(_order_cluster_tokens(grp["tokens"], cw, ch))
        if not orig:
            continue
        avg_conf = sum(t["conf"] for t in grp["tokens"]) / max(1, len(grp["tokens"]))
        if _is_garbage_ocr_text(orig, avg_conf, in_bubble=False):
            continue
        x = _clamp(grp["x1"] / img_w * 100.0, 0.0, 98.0)
        y = _clamp(grp["y1"] / img_h * 100.0, 0.0, 98.0)
        w = _clamp(cw / img_w * 100.0, 3.0, min(44.0, 100.0 - x))
        h = _clamp(ch / img_h * 100.0, 2.5, min(46.0, 100.0 - y))
        blocks.append(
            {
                "x": round(x, 2),
                "y": round(y, 2),
                "w": round(w, 2),
                "h": round(h, 2),
                "orig": orig,
                "trans": "",
            }
        )
    # Manga reading order: top-to-bottom bands, right-to-left within band
    blocks.sort(key=lambda b: (round(b["y"] / 12.0), -b["x"]))
    return blocks


def _invoke_tesseract(exe: str, img_path: Path, lang: str, psm: str = "11") -> str:
    env = {
        **os.environ,
        "OMP_THREAD_LIMIT": "1",
        "OMP_WAIT_POLICY": "PASSIVE",
    }
    proc = subprocess.run(
        [exe, str(img_path), "stdout", "-l", lang, "--oem", "1", "--psm", psm, "tsv"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        env=env,
    )
    if proc.returncode != 0:
        err_line = (proc.stderr or "").strip().splitlines()
        detail = err_line[0][:120] if err_line else "OCR failed"
        raise RuntimeError(f"Tesseract OCR 失败：{detail}")
    return proc.stdout


def detect_speech_bubbles(im_rgb: Image.Image) -> list[dict[str, Any]]:
    """Detect regular and irregular/spiky comic speech bubbles with verified text strokes."""
    orig_w, orig_h = im_rgb.size
    if orig_w < 80 or orig_h < 80:
        return []

    longest = max(orig_w, orig_h)
    scale = min(1.0, 360.0 / float(longest))
    sw = max(1, int(round(orig_w * scale)))
    sh = max(1, int(round(orig_h * scale)))
    small_gray = im_rgb.convert("L").resize((sw, sh), Image.Resampling.BILINEAR)
    # C-speed median filter suppresses halftone/screentone dots
    clean_gray = small_gray.filter(ImageFilter.MedianFilter(size=3))
    # C-speed MinFilter dilates dark ink outlines to seal 1-3px breaks in spiky/open bubbles
    sealed_gray = clean_gray.filter(ImageFilter.MinFilter(size=3))
    orig_bytes = small_gray.tobytes()
    sealed_bytes = sealed_gray.tobytes()

    total = sw * sh
    bright_thr = 196
    visited = bytearray(total)
    q: deque[int] = deque()

    # Flood-fill outer bright margins / gutters on the gap-sealed mask
    for x in range(sw):
        if sealed_bytes[x] >= bright_thr and not visited[x]:
            visited[x] = 1
            q.append(x)
        bot = (sh - 1) * sw + x
        if sealed_bytes[bot] >= bright_thr and not visited[bot]:
            visited[bot] = 1
            q.append(bot)
    for y in range(1, sh - 1):
        left_idx = y * sw
        if sealed_bytes[left_idx] >= bright_thr and not visited[left_idx]:
            visited[left_idx] = 1
            q.append(left_idx)
        right_idx = left_idx + sw - 1
        if sealed_bytes[right_idx] >= bright_thr and not visited[right_idx]:
            visited[right_idx] = 1
            q.append(right_idx)

    while q:
        idx = q.popleft()
        cx = idx % sw
        if cx > 0:
            n = idx - 1
            if not visited[n] and sealed_bytes[n] >= bright_thr:
                visited[n] = 1
                q.append(n)
        if cx + 1 < sw:
            n = idx + 1
            if not visited[n] and sealed_bytes[n] >= bright_thr:
                visited[n] = 1
                q.append(n)
        if idx >= sw:
            n = idx - sw
            if not visited[n] and sealed_bytes[n] >= bright_thr:
                visited[n] = 1
                q.append(n)
        if idx + sw < total:
            n = idx + sw
            if not visited[n] and sealed_bytes[n] >= bright_thr:
                visited[n] = 1
                q.append(n)

    min_area = max(120, int(total * 0.0022))
    max_area = int(total * 0.18)
    inv = 1.0 / scale
    candidates: list[dict[str, Any]] = []
    # Reusable visited tracker for dark-ink component verification
    dark_seen = bytearray(total)
    ink_q: deque[int] = deque()

    for y in range(1, sh - 1):
        row_off = y * sw
        for x in range(1, sw - 1):
            start_idx = row_off + x
            if visited[start_idx] or sealed_bytes[start_idx] < bright_thr:
                continue
            visited[start_idx] = 1
            q.append(start_idx)
            comp_indices: list[int] = []
            x1 = x2 = x
            y1 = y2 = y
            while q:
                cidx = q.popleft()
                comp_indices.append(cidx)
                cy, cx = divmod(cidx, sw)
                if cx < x1:
                    x1 = cx
                elif cx > x2:
                    x2 = cx
                if cy < y1:
                    y1 = cy
                elif cy > y2:
                    y2 = cy
                if cx > 0:
                    n = cidx - 1
                    if not visited[n] and sealed_bytes[n] >= bright_thr:
                        visited[n] = 1
                        q.append(n)
                if cx + 1 < sw:
                    n = cidx + 1
                    if not visited[n] and sealed_bytes[n] >= bright_thr:
                        visited[n] = 1
                        q.append(n)
                if cy > 0:
                    n = cidx - sw
                    if not visited[n] and sealed_bytes[n] >= bright_thr:
                        visited[n] = 1
                        q.append(n)
                if cy + 1 < sh:
                    n = cidx + sw
                    if not visited[n] and sealed_bytes[n] >= bright_thr:
                        visited[n] = 1
                        q.append(n)

            area = len(comp_indices)
            if area < min_area or area > max_area:
                continue
            bw = x2 - x1 + 1
            bh = y2 - y1 + 1
            if bw / sw > 0.44 or bh / sh > 0.46:
                continue
            aspect = max(bw, bh) / float(max(1, min(bw, bh)))
            if aspect > 5.0:
                continue
            fill_ratio = area / float(bw * bh)
            # Relaxed lower bound (0.22) accommodates irregular/spiky shout & cloud bubbles
            if fill_ratio < 0.22:
                continue

            # True topological hole-fill on the local (bw+2)x(bh+2) crop:
            # Everything enclosed by comp_set (including thick dark text strokes of ANY thickness)
            # becomes interior, while the outer black outline, spikes, tails, and background stay outside!
            comp_set = set(comp_indices)
            lw = bw + 2
            lh = bh + 2
            l_total = lw * lh
            ext_visited = bytearray(l_total)
            ext_q: deque[int] = deque()

            def _is_comp_local(lx: int, ly: int) -> bool:
                gx = x1 - 1 + lx
                gy = y1 - 1 + ly
                if gx < 0 or gx >= sw or gy < 0 or gy >= sh:
                    return False
                return (gy * sw + gx) in comp_set

            for lx in range(lw):
                top_li = lx
                if not _is_comp_local(lx, 0) and not ext_visited[top_li]:
                    ext_visited[top_li] = 1
                    ext_q.append(top_li)
                bot_li = (lh - 1) * lw + lx
                if not _is_comp_local(lx, lh - 1) and not ext_visited[bot_li]:
                    ext_visited[bot_li] = 1
                    ext_q.append(bot_li)
            for ly in range(1, lh - 1):
                left_li = ly * lw
                if not _is_comp_local(0, ly) and not ext_visited[left_li]:
                    ext_visited[left_li] = 1
                    ext_q.append(left_li)
                right_li = left_li + lw - 1
                if not _is_comp_local(lw - 1, ly) and not ext_visited[right_li]:
                    ext_visited[right_li] = 1
                    ext_q.append(right_li)

            while ext_q:
                li = ext_q.popleft()
                ly, lx = divmod(li, lw)
                if lx > 0:
                    nli = li - 1
                    if not ext_visited[nli] and not _is_comp_local(lx - 1, ly):
                        ext_visited[nli] = 1
                        ext_q.append(nli)
                if lx + 1 < lw:
                    nli = li + 1
                    if not ext_visited[nli] and not _is_comp_local(lx + 1, ly):
                        ext_visited[nli] = 1
                        ext_q.append(nli)
                if ly > 0:
                    nli = li - lw
                    if not ext_visited[nli] and not _is_comp_local(lx, ly - 1):
                        ext_visited[nli] = 1
                        ext_q.append(nli)
                if ly + 1 < lh:
                    nli = li + lw
                    if not ext_visited[nli] and not _is_comp_local(lx, ly + 1):
                        ext_visited[nli] = 1
                        ext_q.append(nli)

            interior_indices: set[int] = set()
            bright_vals: list[int] = []
            for ly in range(1, lh - 1):
                gy = y1 - 1 + ly
                sroff = gy * sw
                lroff = ly * lw
                for lx in range(1, lw - 1):
                    li = lroff + lx
                    if ext_visited[li]:
                        continue
                    gidx = sroff + (x1 - 1 + lx)
                    interior_indices.add(gidx)
                    v = orig_bytes[gidx]
                    if v >= bright_thr:
                        bright_vals.append(v)

            inner_area = len(interior_indices)
            if inner_area < 40:
                continue
            if bright_vals:
                bright_vals.sort()
                bg_med = bright_vals[len(bright_vals) // 2]
            else:
                bg_med = 245

            dark_set: set[int] = set()
            for gidx in interior_indices:
                v = orig_bytes[gidx]
                if v < 145 and (bg_med - v) >= 65:
                    dark_set.add(gidx)

            dark_ratio = len(dark_set) / float(inner_area)
            if not (0.012 <= dark_ratio <= 0.48):
                continue

            # Count 4-connected dark ink components (glyph strokes) to reject empty/noise bubbles
            glyph_comps = 0
            max_comp_size = 0
            dx1, dy1, dx2, dy2 = sw, sh, 0, 0
            for pidx in dark_set:
                if dark_seen[pidx]:
                    continue
                dark_seen[pidx] = 1
                ink_q.append(pidx)
                csize = 0
                while ink_q:
                    k = ink_q.popleft()
                    csize += 1
                    ky, kx = divmod(k, sw)
                    if kx < dx1:
                        dx1 = kx
                    if kx > dx2:
                        dx2 = kx
                    if ky < dy1:
                        dy1 = ky
                    if ky > dy2:
                        dy2 = ky
                    for nk in (k - 1, k + 1, k - sw, k + sw):
                        if nk in dark_set and not dark_seen[nk]:
                            dark_seen[nk] = 1
                            ink_q.append(nk)
                glyph_comps += 1
                if csize > max_comp_size:
                    max_comp_size = csize
            for pidx in dark_set:
                dark_seen[pidx] = 0

            if glyph_comps < 2 and max_comp_size < max(6, int(inner_area * 0.03)):
                continue

            # Expand slightly around detected ink strokes (keep inside bubble bbox)
            pad_s = 2
            tx1 = max(x1, dx1 - pad_s)
            ty1 = max(y1, dy1 - pad_s)
            tx2 = min(x2, dx2 + pad_s)
            ty2 = min(y2, dy2 + pad_s)

            ox1 = max(0, int(round(x1 * inv)))
            oy1 = max(0, int(round(y1 * inv)))
            ox2 = min(orig_w, int(round((x2 + 1) * inv)))
            oy2 = min(orig_h, int(round((y2 + 1) * inv)))
            ow = ox2 - ox1
            oh = oy2 - oy1
            if ow < 24 or oh < 24:
                continue

            # Tight display box based on actual bubble interior
            tox1 = max(0, int(round(tx1 * inv)))
            toy1 = max(0, int(round(ty1 * inv)))
            tox2 = min(orig_w, int(round((tx2 + 1) * inv)))
            toy2 = min(orig_h, int(round((ty2 + 1) * inv)))

            # Build small component mask at 360px scale so OCR sees pure white outside bubble interior
            mask_w = tx2 - tx1 + 1
            mask_h = ty2 - ty1 + 1
            mask_img = Image.new("L", (mask_w, mask_h), 0)
            m_data = bytearray(mask_w * mask_h)
            for my in range(mask_h):
                sy = ty1 + my
                sroff = sy * sw
                mroff = my * mask_w
                for mx in range(mask_w):
                    sx = tx1 + mx
                    sidx = sroff + sx
                    if sidx in interior_indices:
                        m_data[mroff + mx] = 255
            mask_img.frombytes(bytes(m_data))
            mask_img = mask_img.filter(ImageFilter.MaxFilter(size=3))

            # Sample median bright RGB color inside the bubble
            crop_rgb = im_rgb.crop((tox1, toy1, tox2, toy2))
            cw_r, ch_r = crop_rgb.size
            step = max(1, int(max(cw_r, ch_r) / 16))
            rs: list[int] = []
            gs: list[int] = []
            bs: list[int] = []
            c_bytes = crop_rgb.resize((max(1, cw_r // step), max(1, ch_r // step))).tobytes()
            for ci in range(0, len(c_bytes) - 2, 3):
                r, g, b = c_bytes[ci], c_bytes[ci + 1], c_bytes[ci + 2]
                if (r + g + b) >= 540:
                    rs.append(r)
                    gs.append(g)
                    bs.append(b)
            if rs:
                rs.sort()
                gs.sort()
                bs.sort()
                mid = len(rs) // 2
                bg_hex = f"#{rs[mid]:02x}{gs[mid]:02x}{bs[mid]:02x}"
            else:
                bg_hex = "#ffffff"

            bx = _clamp(tox1 / orig_w * 100.0, 0.0, 96.0)
            by = _clamp(toy1 / orig_h * 100.0, 0.0, 96.0)
            bw_pct = _clamp((tox2 - tox1) / orig_w * 100.0, 3.0, min(44.0, 100.0 - bx))
            bh_pct = _clamp((toy2 - toy1) / orig_h * 100.0, 3.0, min(46.0, 100.0 - by))
            candidates.append(
                {
                    "crop": (tox1, toy1, tox2, toy2),
                    "bubble_rect": (ox1, oy1, ox2, oy2),
                    "mask": mask_img,
                    "x": round(bx, 2),
                    "y": round(by, 2),
                    "w": round(bw_pct, 2),
                    "h": round(bh_pct, 2),
                    "vertical": bool(oh > ow * 1.15),
                    "bg": bg_hex,
                    "area": area,
                }
            )

    candidates.sort(key=lambda c: -c["area"])
    return candidates[:16]


def _extract_bubble_text(
    tsv_text: str, cw: int, ch: int, min_conf: float = 42.0
) -> tuple[str, float]:
    tokens: list[dict[str, Any]] = []
    lines = tsv_text.splitlines()
    for row in lines[1:]:
        cols = row.split("\t")
        if len(cols) < 12 or cols[0] != "5":
            continue
        text = cols[11].strip()
        if not text or not _HAS_CONTENT_RE.search(text):
            continue
        try:
            conf = float(cols[10])
            left, top, width, height = int(cols[6]), int(cols[7]), int(cols[8]), int(cols[9])
        except ValueError:
            continue
        if conf < min_conf or width < 3 or height < 3:
            continue
        tokens.append(
            {
                "x1": left,
                "y1": top,
                "x2": left + width,
                "y2": top + height,
                "text": text,
                "conf": conf,
            }
        )
    if not tokens:
        return "", 0.0
    ordered = _order_cluster_tokens(tokens, cw, ch)
    orig = _join_tokens(ordered)
    avg_conf = sum(t["conf"] for t in tokens) / len(tokens)
    if _is_garbage_ocr_text(orig, avg_conf, in_bubble=True):
        return "", 0.0
    return orig, avg_conf


def run_local_ocr(image_bytes: bytes, ocr_lang: str) -> list[dict[str, Any]]:
    """Run masked irregular-bubble-first local Tesseract OCR with fast single-pass fallback."""
    exe = shutil.which("tesseract")
    if not exe:
        raise ValueError(
            "未检测到本地 Tesseract OCR（Docker 镜像已内置；裸机部署请安装 tesseract-ocr 与对应语言包）。"
        )
    lang = ocr_lang.strip() or "jpn+jpn_vert+eng"
    if not _OCR_LANG_RE.match(lang):
        raise ValueError("OCR 语言包参数无效。")

    lang_parts = [p for p in lang.split("+") if p]
    horiz_parts = [p for p in lang_parts if p != "jpn_vert"]
    horiz_lang = "+".join(horiz_parts) if horiz_parts else lang

    with Image.open(io.BytesIO(image_bytes)) as raw_im:
        im_rgb = ImageOps.exif_transpose(raw_im).convert("RGB")
        orig_w, orig_h = im_rgb.size
        bubbles = detect_speech_bubbles(im_rgb)

        blocks: list[dict[str, Any]] = []
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)

            # Pass 1: Isolated masked-interior per-bubble OCR
            for idx, bubble in enumerate(bubbles):
                ox1, oy1, ox2, oy2 = bubble["crop"]
                crop = im_rgb.crop((ox1, oy1, ox2, oy2)).convert("L")
                crop = ImageOps.autocontrast(crop, cutoff=1)
                cw, ch = crop.size
                mask_img = bubble.get("mask")
                if mask_img is not None:
                    scaled_mask = mask_img.resize((cw, ch), Image.Resampling.NEAREST)
                    white_bg = Image.new("L", (cw, ch), 255)
                    crop = Image.composite(crop, white_bg, scaled_mask)
                longest_crop = max(cw, ch)
                if 0 < longest_crop < 180:
                    sc = min(2.5, 240.0 / longest_crop)
                    crop = crop.resize(
                        (max(1, int(cw * sc)), max(1, int(ch * sc))),
                        Image.Resampling.LANCZOS,
                    )
                    cw, ch = crop.size
                elif longest_crop > 640:
                    sc = 640.0 / longest_crop
                    crop = crop.resize(
                        (max(1, int(cw * sc)), max(1, int(ch * sc))),
                        Image.Resampling.BILINEAR,
                    )
                    cw, ch = crop.size

                # Clean 12px white border padding helps Tesseract segment tight bubble text
                padded = Image.new("L", (cw + 24, ch + 24), 255)
                padded.paste(crop, (12, 12))
                crop_path = tmp_dir / f"b{idx}.png"
                padded.save(crop_path, "PNG", compress_level=1)
                use_vert = bool(bubble["vertical"] and "jpn_vert" in lang_parts)
                try:
                    tsv = _invoke_tesseract(
                        exe,
                        crop_path,
                        "jpn_vert" if use_vert else horiz_lang,
                        psm="5" if use_vert else "6",
                    )
                    orig, _conf = _extract_bubble_text(
                        tsv, cw + 24, ch + 24, min_conf=42.0
                    )
                except Exception:
                    continue
                if not orig:
                    continue
                blocks.append(
                    {
                        "x": bubble["x"],
                        "y": bubble["y"],
                        "w": bubble["w"],
                        "h": bubble["h"],
                        "orig": orig,
                        "trans": "",
                        "in_bubble": True,
                        "bg": bubble["bg"],
                        "fg": "#111111",
                        "vertical": bool(bubble["vertical"]),
                    }
                )

            # Pass 2: Single fast full-page sparse fallback (max 1280px, Pass 1 rects masked white)
            im = im_rgb.convert("L")
            im = ImageOps.autocontrast(im, cutoff=1)
            longest = max(im.width, im.height)
            scale_fb = 1.0
            if longest > 1280:
                scale_fb = 1280.0 / float(longest)
                im = im.resize(
                    (max(1, int(im.width * scale_fb)), max(1, int(im.height * scale_fb))),
                    Image.Resampling.BILINEAR,
                )
            elif 0 < longest < 900:
                scale_fb = min(1.6, 1100.0 / float(longest))
                im = im.resize(
                    (max(1, int(im.width * scale_fb)), max(1, int(im.height * scale_fb))),
                    Image.Resampling.BILINEAR,
                )

            if blocks:
                draw = ImageDraw.Draw(im)
                for blk in blocks:
                    rx1 = int(blk["x"] / 100.0 * im.width)
                    ry1 = int(blk["y"] / 100.0 * im.height)
                    rx2 = int((blk["x"] + blk["w"]) / 100.0 * im.width)
                    ry2 = int((blk["y"] + blk["h"]) / 100.0 * im.height)
                    draw.rectangle((rx1, ry1, rx2, ry2), fill=255)

            img_w, img_h = im.size
            img_path = tmp_dir / "page.png"
            im.save(img_path, "PNG", compress_level=1)
            primary_tsv = _invoke_tesseract(exe, img_path, lang, psm="11")
            fallback_blocks = parse_tesseract_tsv(primary_tsv, img_w, img_h, min_conf=62.0)

            for fb in fallback_blocks:
                if all(_bbox_iou(fb, existing) < 0.20 for existing in blocks):
                    blocks.append(
                        {
                            **fb,
                            "in_bubble": False,
                            "bg": "",
                            "fg": "",
                            "vertical": False,
                        }
                    )

            blocks.sort(key=lambda b: (round(b["y"] / 12.0), -b["x"]))
            return blocks


def parse_translation_blocks(raw_text: str) -> list[dict[str, Any]]:
    """Parse Vision LLM or JSON translation response into percentage overlay blocks."""
    cleaned = raw_text.strip()
    fence = _FENCE_RE.search(cleaned)
    if fence:
        cleaned = fence.group(1).strip()

    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError:
        start = cleaned.find("[")
        end = cleaned.rfind("]")
        if start == -1 or end <= start:
            return []
        try:
            data = json.loads(cleaned[start : end + 1])
        except json.JSONDecodeError:
            return []

    if isinstance(data, dict):
        data = data.get("blocks", data.get("items", data.get("translations", [])))
    if not isinstance(data, list):
        return []

    blocks: list[dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        trans = str(item.get("trans", "")).strip()
        if not trans:
            continue
        orig = str(item.get("orig", "")).strip()

        x = y = w = h = None
        bbox = item.get("bbox")
        if isinstance(bbox, list) and len(bbox) == 4:
            try:
                x1, y1, x2, y2 = (float(v) for v in bbox)
                if max(abs(x1), abs(y1), abs(x2), abs(y2)) > 100.0:
                    x1, y1, x2, y2 = x1 / 10.0, y1 / 10.0, x2 / 10.0, y2 / 10.0
                if x2 > x1 and y2 > y1:
                    x, y, w, h = x1, y1, x2 - x1, y2 - y1
            except (TypeError, ValueError):
                continue
        elif all(k in item for k in ("x", "y", "w", "h")):
            try:
                x = float(item["x"])
                y = float(item["y"])
                w = float(item["w"])
                h = float(item["h"])
            except (TypeError, ValueError):
                continue

        if x is None or y is None or w is None or h is None or w <= 0 or h <= 0:
            continue

        x = _clamp(x, 0.0, 98.0)
        y = _clamp(y, 0.0, 98.0)
        w = _clamp(w, 2.0, 100.0 - x)
        h = _clamp(h, 2.0, 100.0 - y)
        blocks.append(
            {
                "x": round(x, 2),
                "y": round(y, 2),
                "w": round(w, 2),
                "h": round(h, 2),
                "orig": orig,
                "trans": trans,
            }
        )
    return blocks


def _build_vision_prompt(target_lang: str) -> str:
    return (
        f"You are a comic/manga translator. Detect every speech bubble, caption box, "
        f"and legible dialogue text in this image and translate it naturally into {target_lang}. "
        f"Ignore pure background noise or tiny decorative marks. "
        f"Return ONLY a JSON array (no extra text) where each element is an object:\n"
        f'{{"bbox": [x1, y1, x2, y2], "orig": "original text", "trans": "translated text"}}\n'
        f"Coordinates must be integers on a 0 to 1000 scale relative to image width and height "
        f"(0,0 = top-left; 1000,1000 = bottom-right). "
        f"If there is no dialogue text, return []."
    )


class TranslationService:
    """Manages multi-engine translation configuration, SQLite cache, and API calls."""

    _mt_min_intervals: dict[str, float] = dict(_MT_MIN_INTERVAL)
    _retry_delays: tuple[float, ...] = (1.5, 3.0, 5.0)

    def __init__(self, db: Database, config: Config) -> None:
        self.db = db
        self.config = config
        self._limit = asyncio.Semaphore(2)
        self._ocr_sem = asyncio.Semaphore(1)
        self._mt_lock = asyncio.Lock()
        self._mt_last_ts = 0.0
        self._inflight_pages: dict[tuple[str, int, str, str], asyncio.Task[dict[str, Any]]] = {}
        self._http_session: aiohttp.ClientSession | None = None

    async def _get_http_session(self) -> aiohttp.ClientSession:
        if self._http_session is None or self._http_session.closed:
            connector = aiohttp.TCPConnector(limit=8, ttl_dns_cache=300)
            self._http_session = aiohttp.ClientSession(connector=connector)
        return self._http_session

    async def close(self) -> None:
        if self._http_session is not None and not self._http_session.closed:
            await self._http_session.close()
        self._http_session = None

    def get_effective_config(self) -> TranslationConfig:
        engine = self.db.get_setting("translate_engine", self.config.translate_engine).strip().lower()
        if engine not in VALID_ENGINES:
            engine = "ocr_mt"
        provider = (
            self.db.get_setting("translate_mt_provider", self.config.translate_mt_provider)
            .strip()
            .lower()
        )
        if provider not in VALID_MT_PROVIDERS:
            provider = "deeplx"
        return TranslationConfig(
            engine=engine,
            ocr_lang=(
                self.db.get_setting("translate_ocr_lang", self.config.translate_ocr_lang).strip()
                or "jpn+jpn_vert+eng"
            ),
            mt_provider=provider,
            mt_base=self.db.get_setting("translate_mt_base", self.config.translate_mt_base).strip(),
            mt_key=self.db.get_setting("translate_mt_key", self.config.translate_mt_key).strip(),
            mt_app_id=self.db.get_setting(
                "translate_mt_app_id", self.config.translate_mt_app_id
            ).strip(),
            manga_base=self.db.get_setting(
                "translate_manga_base", self.config.translate_manga_base
            ).strip(),
            api_base=self.db.get_setting(
                "translate_api_base", self.config.translate_api_base
            ).strip(),
            api_key=self.db.get_setting(
                "translate_api_key", self.config.translate_api_key
            ).strip(),
            model=(
                self.db.get_setting("translate_model", self.config.translate_model).strip()
                or "gpt-4o-mini"
            ),
            target_lang=(
                self.db.get_setting(
                    "translate_target_lang", self.config.translate_target_lang
                ).strip()
                or "简体中文"
            ),
        )

    def get_public_config(self, is_admin: bool = False) -> dict[str, Any]:
        cfg = self.get_effective_config()
        if not is_admin:
            return {
                "enabled": cfg.enabled,
                "engine": cfg.engine,
                "target_lang": cfg.target_lang,
            }
        return {
            "enabled": cfg.enabled,
            "engine": cfg.engine,
            "ocr_lang": cfg.ocr_lang,
            "mt_provider": cfg.mt_provider,
            "mt_base": cfg.mt_base,
            "mt_app_id": cfg.mt_app_id,
            "has_mt_key": bool(cfg.mt_key),
            "manga_base": cfg.manga_base,
            "api_base": cfg.api_base,
            "has_key": bool(cfg.api_key),
            "has_llm_key": bool(cfg.api_key),
            "model": cfg.model,
            "target_lang": cfg.target_lang,
        }

    def save_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        current = self.get_effective_config()
        engine = str(payload.get("engine", current.engine)).strip().lower()
        if engine not in VALID_ENGINES:
            raise ValueError("不支持的翻译引擎。")

        mt_provider = str(payload.get("mt_provider", current.mt_provider)).strip().lower()
        if mt_provider not in VALID_MT_PROVIDERS:
            raise ValueError("不支持的机翻提供方。")

        ocr_lang = str(payload.get("ocr_lang", current.ocr_lang)).strip() or "jpn+jpn_vert+eng"
        if not _OCR_LANG_RE.match(ocr_lang):
            raise ValueError("OCR 语言包格式无效。")

        mt_base = (
            _validate_http_url(str(payload["mt_base"]), "机翻 API 地址")
            if "mt_base" in payload
            else current.mt_base
        )
        manga_base = (
            _validate_http_url(str(payload["manga_base"]), "manga-image-translator 地址")
            if "manga_base" in payload
            else current.manga_base
        )
        api_base = (
            _validate_http_url(str(payload["api_base"]), "LLM API 地址")
            if "api_base" in payload
            else current.api_base
        )
        mt_app_id = (
            str(payload["mt_app_id"]).strip()[:128]
            if "mt_app_id" in payload
            else current.mt_app_id
        )
        model = (
            str(payload["model"]).strip()[:100] or "gpt-4o-mini"
            if "model" in payload
            else current.model
        )
        target_lang = (
            str(payload["target_lang"]).strip()[:32] or "简体中文"
            if "target_lang" in payload
            else current.target_lang
        )

        self.db.set_setting("translate_engine", engine)
        self.db.set_setting("translate_ocr_lang", ocr_lang)
        self.db.set_setting("translate_mt_provider", mt_provider)
        self.db.set_setting("translate_mt_base", mt_base)
        self.db.set_setting("translate_mt_app_id", mt_app_id)
        self.db.set_setting("translate_manga_base", manga_base)
        self.db.set_setting("translate_api_base", api_base)
        self.db.set_setting("translate_model", model)
        self.db.set_setting("translate_target_lang", target_lang)

        if payload.get("clear_mt_key"):
            self.db.set_setting("translate_mt_key", "")
        else:
            new_mt_key = payload.get("mt_key")
            if isinstance(new_mt_key, str) and new_mt_key.strip():
                if len(new_mt_key.strip()) > 512:
                    raise ValueError("机翻 API Key 过长。")
                self.db.set_setting("translate_mt_key", new_mt_key.strip())

        if payload.get("clear_key") or payload.get("clear_llm_key"):
            self.db.set_setting("translate_api_key", "")
        else:
            new_key = payload.get("api_key")
            if isinstance(new_key, str) and new_key.strip():
                if len(new_key.strip()) > 512:
                    raise ValueError("LLM API Key 过长。")
                self.db.set_setting("translate_api_key", new_key.strip())

        return self.get_public_config(is_admin=True)

    def _cache_lang_key(self, engine: str, lang: str) -> str:
        return f"{engine}:{lang}"

    def get_cached(
        self, book_key: str, page: int, engine: str, target_lang: str
    ) -> dict[str, Any] | None:
        key = self._cache_lang_key(engine, target_lang)
        row = self.db.execute(
            "SELECT blocks FROM translations WHERE book = ? AND page = ? AND target_lang = ?",
            (book_key, page, key),
        ).fetchone()
        if not row:
            return None
        try:
            data = json.loads(row[0])
        except json.JSONDecodeError:
            return None
        if isinstance(data, list):
            return {"mode": "blocks", "blocks": data}
        if isinstance(data, dict) and data.get("mode") in ("blocks", "image"):
            return data
        return None

    def save_cached(
        self, book_key: str, page: int, engine: str, target_lang: str, payload: dict[str, Any]
    ) -> None:
        key = self._cache_lang_key(engine, target_lang)
        self.db.execute(
            "INSERT OR REPLACE INTO translations VALUES(?, ?, ?, ?, ?)",
            (
                book_key,
                page,
                key,
                json.dumps(payload, ensure_ascii=False),
                time.time(),
            ),
        )
        self.db.commit()

    async def _paced_mt_json(
        self,
        session: aiohttp.ClientSession,
        method: str,
        url: str,
        provider: str,
        label: str,
        *,
        check_json_code: bool = False,
        content_type: str | None = "application/json",
        **kwargs: Any,
    ) -> Any:
        transient_http = (429, 502, 503, 504)
        min_gap = float(self._mt_min_intervals.get(provider, 0.2))
        max_attempts = len(self._retry_delays) + 1
        deadline = time.monotonic() + 50.0
        async with self._mt_lock:
            for attempt in range(max_attempts):
                if min_gap > 0.0 and self._mt_last_ts > 0.0:
                    wait_gap = min_gap - (time.monotonic() - self._mt_last_ts)
                    if wait_gap > 0.0:
                        await asyncio.sleep(wait_gap)

                retry_after_raw = ""
                data: Any = None
                is_network_err = False
                status = 0
                try:
                    async with session.request(method, url, **kwargs) as resp:
                        status = resp.status
                        retry_after_raw = resp.headers.get("Retry-After", "").strip()
                        if status in transient_http:
                            pass
                        elif status >= 400:
                            raise RuntimeError(f"{label}返回错误（HTTP {status}）。")
                        else:
                            data = await resp.json(content_type=content_type)
                except (asyncio.TimeoutError, aiohttp.ClientError) as exc:
                    logger.warning("%s network/timeout error: %s", label, type(exc).__name__)
                    is_network_err = True
                    status = 504
                self._mt_last_ts = time.monotonic()

                is_rate_limit = status == 429
                if (
                    not is_network_err
                    and check_json_code
                    and isinstance(data, dict)
                    and data.get("code") in transient_http
                ):
                    code_val = int(data["code"])
                    status = code_val
                    if code_val == 429:
                        is_rate_limit = True
                if (
                    not is_rate_limit
                    and not is_network_err
                    and provider == "baidu"
                    and isinstance(data, dict)
                    and str(data.get("error_code", "")) == "54003"
                ):
                    is_rate_limit = True
                    status = 429

                if is_network_err or status in transient_http:
                    delay = self._retry_delays[attempt] if attempt < len(self._retry_delays) else 0.0
                    if retry_after_raw:
                        try:
                            parsed_ra = float(retry_after_raw)
                            delay = max(0.5, min(10.0, parsed_ra))
                        except ValueError:
                            pass
                    if attempt + 1 < max_attempts and time.monotonic() + delay < deadline:
                        logger.warning(
                            "%s returned %s (attempt %d/%d), retrying in %.1fs",
                            label,
                            "timeout/network error" if is_network_err else f"HTTP {status}",
                            attempt + 1,
                            max_attempts,
                            delay,
                        )
                        if delay > 0.0:
                            await asyncio.sleep(delay)
                        continue
                    if is_rate_limit:
                        raise RuntimeError(
                            f"{label}触发限流（HTTP 429），已自动重试仍被拒绝，请稍等几秒再试或切换其他翻译源。"
                        )
                    if is_network_err:
                        raise RuntimeError(
                            f"{label}请求超时或连接中断，已自动重试仍失败，请检查翻译服务网络状态。"
                        )
                    raise RuntimeError(
                        f"{label}上游超时或暂不可用（HTTP {status}），已自动重试仍失败，请检查服务网络/代理后重试。"
                    )

                return data

        raise RuntimeError(f"{label}返回错误。")

    async def _translate_chunk_batched(
        self, chunk: list[str], call_single: Any
    ) -> list[str]:
        if not chunk:
            return []
        if len(chunk) == 1:
            return [await call_single(chunk[0])]
        joined = "\n".join(chunk)
        raw = await call_single(joined)
        split = _split_translated_lines(raw, len(chunk))
        if split is not None:
            return split
        mid = len(chunk) // 2
        left = await self._translate_chunk_batched(chunk[:mid], call_single)
        right = await self._translate_chunk_batched(chunk[mid:], call_single)
        return left + right

    async def _translate_texts_mt(
        self, cfg: TranslationConfig, texts: list[str], target_lang: str
    ) -> list[str]:
        if not texts:
            return []
        provider = cfg.mt_provider
        timeout = aiohttp.ClientTimeout(total=45 if provider == "openai_text" else 20)
        session = await self._get_http_session()
        if provider == "deeplx":
            url = cfg.mt_base
            code = map_target_lang(target_lang, "deeplx")
            headers = {"Content-Type": "application/json"}
            if cfg.mt_key:
                headers["Authorization"] = f"Bearer {cfg.mt_key}"

            async def _call_deeplx(text: str) -> str:
                body = {"text": text, "source_lang": "auto", "target_lang": code}
                data = await self._paced_mt_json(
                    session,
                    "POST",
                    url,
                    "deeplx",
                    "DeepLX",
                    check_json_code=True,
                    headers=headers,
                    json=body,
                    timeout=timeout,
                )
                return str(data.get("data") or "").strip() if isinstance(data, dict) else ""

            out: list[str] = []
            for chunk in _chunk_lines(texts, 1200):
                out.extend(await self._translate_chunk_batched(chunk, _call_deeplx))
            return out

        if provider == "deepl":
            url = cfg.mt_base or "https://api-free.deepl.com/v2/translate"
            code = map_target_lang(target_lang, "deepl")
            headers = {
                "Authorization": f"DeepL-Auth-Key {cfg.mt_key}",
                "Content-Type": "application/json",
            }
            body = {"text": texts, "target_lang": code}
            data = await self._paced_mt_json(
                session,
                "POST",
                url,
                "deepl",
                "DeepL",
                headers=headers,
                json=body,
                timeout=timeout,
            )
            items = data.get("translations", []) if isinstance(data, dict) else []
            return [str(item.get("text") or "").strip() for item in items]

        if provider == "libretranslate":
            url = cfg.mt_base
            code = map_target_lang(target_lang, "libretranslate")

            async def _call_libre(text: str) -> str:
                body: dict[str, Any] = {"q": text, "source": "auto", "target": code}
                if cfg.mt_key:
                    body["api_key"] = cfg.mt_key
                data = await self._paced_mt_json(
                    session,
                    "POST",
                    url,
                    "libretranslate",
                    "LibreTranslate",
                    json=body,
                    timeout=timeout,
                )
                return (
                    str(data.get("translatedText") or "").strip()
                    if isinstance(data, dict)
                    else ""
                )

            out = []
            for chunk in _chunk_lines(texts, 1200):
                out.extend(await self._translate_chunk_batched(chunk, _call_libre))
            return out

        if provider == "baidu":
            url = cfg.mt_base or "https://fanyi-api.baidu.com/api/trans/vip/translate"
            code = map_target_lang(target_lang, "baidu")
            query = "\n".join(texts)
            salt = str(secrets.randbelow(10_000_000) + 1)
            sign = hashlib.md5(
                f"{cfg.mt_app_id}{query}{salt}{cfg.mt_key}".encode("utf-8")
            ).hexdigest()
            params = {
                "q": query,
                "from": "auto",
                "to": code,
                "appid": cfg.mt_app_id,
                "salt": salt,
                "sign": sign,
            }
            data = await self._paced_mt_json(
                session,
                "POST",
                url,
                "baidu",
                "百度翻译",
                data=params,
                timeout=timeout,
            )
            if isinstance(data, dict) and "error_code" in data:
                raise RuntimeError(
                    f"百度翻译错误 {data['error_code']}: {data.get('error_msg', '')}"
                )
            results = [
                str(item.get("dst") or "").strip()
                for item in (data.get("trans_result", []) if isinstance(data, dict) else [])
            ]
            return results

        if provider == "google":
            url = cfg.mt_base or "https://translate.googleapis.com/translate_a/single"
            code = map_target_lang(target_lang, "google")

            async def _call_google(text: str) -> str:
                params = {"client": "gtx", "sl": "auto", "tl": code, "dt": "t", "q": text}
                data = await self._paced_mt_json(
                    session,
                    "GET",
                    url,
                    "google",
                    "Google 机翻",
                    content_type=None,
                    params=params,
                    timeout=timeout,
                )
                translated = "".join(
                    str(seg[0]) for seg in (data[0] or []) if seg and seg[0]
                )
                return translated.strip()

            out = []
            for chunk in _chunk_lines(texts, 1200):
                out.extend(await self._translate_chunk_batched(chunk, _call_google))
            return out

        if provider == "openai_text":
            base = (cfg.mt_base or cfg.api_base).rstrip("/")
            url = f"{base}/chat/completions"
            headers = {"Content-Type": "application/json"}
            key = cfg.mt_key or cfg.api_key
            if key:
                headers["Authorization"] = f"Bearer {key}"
            prompt = (
                f"Translate each item in the following JSON string array into {target_lang}. "
                f"Return ONLY a JSON array of translated strings with the exact same length.\n"
                f"{json.dumps(texts, ensure_ascii=False)}"
            )
            body = {
                "model": cfg.model,
                "temperature": 0.1,
                "messages": [{"role": "user", "content": prompt}],
            }
            data = await self._paced_mt_json(
                session,
                "POST",
                url,
                "openai_text",
                "文本翻译模型",
                headers=headers,
                json=body,
                timeout=timeout,
            )
            raw_content = str(data["choices"][0]["message"]["content"]).strip()
            fence = _FENCE_RE.search(raw_content)
            if fence:
                raw_content = fence.group(1).strip()
            parsed = json.loads(raw_content)
            if isinstance(parsed, list) and len(parsed) == len(texts):
                return [str(x).strip() for x in parsed]
            raise RuntimeError("文本翻译模型返回格式不匹配。")

        raise ValueError("不支持的机翻提供方。")

    async def _call_manga_translator(
        self, cfg: TranslationConfig, image_bytes: bytes, target_lang: str
    ) -> dict[str, Any]:
        url = cfg.manga_base.rstrip("/") + "/translate/with-form/image"
        lang_code = map_target_lang(target_lang, "manga_translator")
        form = aiohttp.FormData()
        form.add_field("image", image_bytes, filename="page.png", content_type="image/png")
        form.add_field("config", json.dumps({"translator": {"target_lang": lang_code}}))
        timeout = aiohttp.ClientTimeout(total=120)
        session = await self._get_http_session()
        async with session.post(url, data=form, timeout=timeout) as resp:
            if resp.status >= 400:
                raise RuntimeError(
                    f"manga-image-translator 返回错误（HTTP {resp.status}）。"
                )
            ctype = (resp.headers.get("Content-Type") or "").lower()
            raw = await resp.read()
            if ctype.startswith("image/"):
                mime = ctype.split(";", 1)[0].strip()
                b64 = base64.b64encode(raw).decode("ascii")
                return {"mode": "image", "image": f"data:{mime};base64,{b64}", "blocks": []}
            blocks = parse_translation_blocks(raw.decode("utf-8", errors="replace"))
            return {"mode": "blocks", "blocks": blocks}

    async def _call_vision_api(
        self, cfg: TranslationConfig, image_b64: str, mime: str, target_lang: str
    ) -> list[dict[str, Any]]:
        url = cfg.api_base.rstrip("/") + "/chat/completions"
        headers = {
            "Authorization": f"Bearer {cfg.api_key}",
            "Content-Type": "application/json",
        }
        body = {
            "model": cfg.model,
            "temperature": 0.1,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": _build_vision_prompt(target_lang)},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:{mime};base64,{image_b64}"},
                        },
                    ],
                }
            ],
        }
        timeout = aiohttp.ClientTimeout(total=90)
        session = await self._get_http_session()
        async with session.post(url, headers=headers, json=body, timeout=timeout) as resp:
            if resp.status >= 400:
                text = (await resp.text())[:200]
                logger.warning("Translation API HTTP %s: %s", resp.status, text)
                raise RuntimeError(f"翻译接口返回错误（HTTP {resp.status}）。")
            data = await resp.json()

        try:
            content = data["choices"][0]["message"]["content"]
            if isinstance(content, list):
                content = "".join(
                    part.get("text", "") for part in content if isinstance(part, dict)
                )
        except Exception as exc:
            raise RuntimeError("翻译接口返回格式无效。") from exc

        return parse_translation_blocks(str(content))

    async def _execute_translate_page(
        self,
        image_bytes: bytes,
        book_key: str,
        page: int,
        cfg: TranslationConfig,
        lang: str,
    ) -> dict[str, Any]:
        engine = cfg.engine
        async with self._limit:
            if engine == "ocr_mt":
                async with self._ocr_sem:
                    regions = await asyncio.to_thread(run_local_ocr, image_bytes, cfg.ocr_lang)
                if not regions:
                    result: dict[str, Any] = {"mode": "blocks", "blocks": []}
                else:
                    translated = await self._translate_texts_mt(
                        cfg, [r["orig"] for r in regions], lang
                    )
                    blocks = []
                    for region, trans in zip(regions, translated):
                        if trans:
                            blocks.append({**region, "trans": trans})
                    result = {"mode": "blocks", "blocks": blocks}
            elif engine == "manga_translator":
                result = await self._call_manga_translator(cfg, image_bytes, lang)
            else:
                image_b64, mime = await asyncio.to_thread(
                    prepare_image_for_vision, image_bytes
                )
                blocks = await self._call_vision_api(cfg, image_b64, mime, lang)
                result = {"mode": "blocks", "blocks": blocks}

        self.save_cached(book_key, page, engine, lang, result)
        return {**result, "cached": False, "target_lang": lang, "engine": engine}

    async def translate_page(
        self,
        image_bytes: bytes,
        book_key: str,
        page: int,
        target_lang: str | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        cfg = self.get_effective_config()
        lang = (target_lang or cfg.target_lang).strip() or cfg.target_lang
        engine = cfg.engine

        if not force:
            cached = self.get_cached(book_key, page, engine, lang)
            if cached is not None:
                return {**cached, "cached": True, "target_lang": lang, "engine": engine}

        if not cfg.enabled:
            raise ValueError("管理员尚未配置当前选中的翻译引擎。")

        if force:
            return await self._execute_translate_page(image_bytes, book_key, page, cfg, lang)

        inflight_key = (book_key, page, engine, lang)
        existing = self._inflight_pages.get(inflight_key)
        if existing is not None:
            return dict(await existing)

        task = asyncio.create_task(
            self._execute_translate_page(image_bytes, book_key, page, cfg, lang)
        )
        self._inflight_pages[inflight_key] = task
        try:
            return dict(await task)
        finally:
            if self._inflight_pages.get(inflight_key) is task:
                self._inflight_pages.pop(inflight_key, None)

    async def handle_config(self, request: web.Request) -> web.Response:
        is_admin = bool(request["u"]["admin"])
        if request.method == "GET":
            return web.json_response(self.get_public_config(is_admin=is_admin))

        if not is_admin:
            return fail("需要管理员权限。", 403)
        try:
            payload = await request.json()
            if not isinstance(payload, dict):
                raise ValueError("请求体必须是 JSON 对象。")
            result = self.save_config(payload)
            return web.json_response(result)
        except ValueError as exc:
            return fail(str(exc), 400)

    async def handle_translate(self, request: web.Request) -> web.Response:
        lib: Library = request["lib"]
        key = request.match_info["key"]
        page = int(request.match_info["page"])
        if key not in lib.books:
            return fail("书目已变化，请刷新。", 404)
        book = lib.books[key]
        if not 1 <= page <= len(book.files):
            return fail("页码超出范围。", 404)

        force = False
        target_lang: str | None = None
        if request.content_length:
            try:
                payload = await request.json()
                if isinstance(payload, dict):
                    force = bool(payload.get("force"))
                    raw_lang = payload.get("target_lang")
                    if isinstance(raw_lang, str) and raw_lang.strip():
                        target_lang = raw_lang.strip()[:32]
            except Exception:
                return fail("请求体必须是有效的 JSON。", 400)

        try:
            image_bytes = await asyncio.to_thread(lib.read_page_bytes, book, page)
            result = await self.translate_page(
                image_bytes, key, page, target_lang=target_lang, force=force
            )
            return web.json_response(result)
        except ValueError as exc:
            return fail(str(exc), 400)
        except Exception as exc:
            logger.warning("Comic translation failed: %s", exc)
            return fail(str(exc)[:160] or "翻译失败，请稍后重试。", 502)

    async def handle_save_blocks(self, request: web.Request) -> web.Response:
        lib: Library = request["lib"]
        key = request.match_info["key"]
        page = int(request.match_info["page"])
        if key not in lib.books or not 1 <= page <= len(lib.books[key].files):
            return fail("书目或页码无效。", 404)

        try:
            payload = await request.json()
            if not isinstance(payload, dict) or not isinstance(payload.get("blocks"), list):
                raise ValueError("无效的译文数据。")
            raw_blocks = payload["blocks"]
            if len(raw_blocks) > 200:
                raise ValueError("气泡数量超出上限。")
            cleaned: list[dict[str, Any]] = []
            for item in raw_blocks:
                if not isinstance(item, dict):
                    continue
                trans = str(item.get("trans", "")).strip()
                if not trans:
                    continue
                orig = str(item.get("orig", "")).strip()[:1000]
                x = _clamp(float(item.get("x", 0)), 0.0, 98.0)
                y = _clamp(float(item.get("y", 0)), 0.0, 98.0)
                w = _clamp(float(item.get("w", 10)), 2.0, 100.0 - x)
                h = _clamp(float(item.get("h", 6)), 2.0, 100.0 - y)
                entry_blk: dict[str, Any] = {
                    "x": round(x, 2),
                    "y": round(y, 2),
                    "w": round(w, 2),
                    "h": round(h, 2),
                    "orig": orig,
                    "trans": trans[:1000],
                }
                if "in_bubble" in item:
                    entry_blk["in_bubble"] = bool(item.get("in_bubble"))
                bg_val = str(item.get("bg", "")).strip()
                if re.fullmatch(r"#[0-9a-fA-F]{3,6}", bg_val):
                    entry_blk["bg"] = bg_val
                fg_val = str(item.get("fg", "")).strip()
                if re.fullmatch(r"#[0-9a-fA-F]{3,6}", fg_val):
                    entry_blk["fg"] = fg_val
                if "vertical" in item:
                    entry_blk["vertical"] = bool(item.get("vertical"))
                cleaned.append(entry_blk)
        except Exception as exc:
            return fail(str(exc) or "无效的译文数据。", 400)

        cfg = self.get_effective_config()
        lang = str(payload.get("target_lang") or cfg.target_lang).strip()[:32] or cfg.target_lang
        result = {"mode": "blocks", "blocks": cleaned}
        self.save_cached(key, page, cfg.engine, lang, result)
        return web.json_response(
            {**result, "cached": True, "target_lang": lang, "engine": cfg.engine}
        )
