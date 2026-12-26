"""Two-layer comic translation: Layer 1 (ONNX / Vision LLM / external) + Layer 2 (MT / Colloquial LLM)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import ipaddress
import json
import logging
import os
import re
import secrets
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web
from PIL import Image, ImageOps

from moyu.accounts import fail
from moyu.config import Config
from moyu.db import Database
from moyu.library import Library
from moyu.onnx_ocr import (
    MODEL_GROUPS,
    OnnxMangaOcr,
    VALID_CHARSPOT_TIERS,
    VALID_ONNX_MODES,
    normalize_hf_endpoint,
    sample_bubble_colors,
)
from moyu.typeset import (
    MAX_FONT_BYTES,
    find_cjk_font,
    list_available_fonts,
    validate_font_bytes,
)

logger = logging.getLogger("moyu.translate")

VALID_OCR_ENGINES = ("onnx", "vision_llm", "manga_translator")
VALID_ENGINES = VALID_OCR_ENGINES
VALID_MT_PROVIDERS = ("deeplx", "deepl", "libretranslate", "baidu", "google", "llm")

_LEGACY_ENGINE_TO_OCR = {
    "ocr_mt": "onnx",
    "tesseract": "onnx",
    "onnx": "onnx",
    "vision_llm": "vision_llm",
    "manga_translator": "manga_translator",
}

_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)
_NEWLINES_RE = re.compile(r"[\r\n]+")

_MT_MIN_INTERVAL: dict[str, float] = {
    "deeplx": 1.1,
    "google": 0.6,
    "baidu": 1.05,
    "libretranslate": 0.3,
    "deepl": 0.2,
    "llm": 0.2,
}


def _normalize_mt_provider(raw: str) -> str:
    val = raw.strip().lower()
    if val == "openai_text":
        return "llm"
    return val


def _normalize_ocr_engine(raw: str) -> str:
    return _LEGACY_ENGINE_TO_OCR.get(raw.strip().lower(), "")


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
    ocr_engine: str
    onnx_mode: str
    charspot_tier: str
    hf_endpoint: str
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
    def engine(self) -> str:
        return self.ocr_engine

    @property
    def enabled(self) -> bool:
        if self.ocr_engine == "manga_translator":
            return bool(self.manga_base)
        if self.ocr_engine == "vision_llm":
            return bool((self.api_base or self.mt_base) and self.model)
        if self.mt_provider == "google":
            return True
        if self.mt_provider == "deepl":
            return bool(self.mt_key)
        if self.mt_provider == "baidu":
            return bool(self.mt_app_id and self.mt_key)
        if self.mt_provider == "llm":
            return bool((self.api_base or self.mt_base) and self.model)
        return bool(self.mt_base)


def prepare_image_for_vision(raw: bytes, max_dim: int = 1600) -> tuple[str, str]:
    """Resize comic page image if needed and return ``(base64_data, mime_type)``."""
    with Image.open(io.BytesIO(raw)) as im:
        im = ImageOps.exif_transpose(im).convert("RGB")
        if max(im.width, im.height) > max_dim:
            im.thumbnail((max_dim, max_dim))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=85)
    return base64.b64encode(buf.getvalue()).decode("ascii"), "image/jpeg"


def _build_vision_prompt(target_lang: str) -> str:
    return (
        f"You are a professional comic/manga translator fluent in all languages. "
        f"Detect every speech bubble, caption box, and legible dialogue text in this image "
        f"(regardless of source language) and translate it naturally and colloquially into {target_lang}, "
        f"keeping lines concise enough to fit back inside speech bubbles. "
        f"Ignore tiny background noise or purely decorative marks. "
        f"Return ONLY a JSON array (no extra text) where each element is:\n"
        f'{{"bbox": [x1, y1, x2, y2], "orig": "original text", "trans": "translated text", "in_bubble": true}}\n'
        f"Set in_bubble to true for text inside speech bubbles/caption boxes and false for free text over artwork. "
        f"Coordinates must be integers on a 0 to 1000 scale relative to image width and height "
        f"(0,0 = top-left; 1000,1000 = bottom-right). If there is no dialogue text, return []."
    )


def _enrich_vision_blocks(image_bytes: bytes, blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not blocks:
        return []
    with Image.open(io.BytesIO(image_bytes)) as raw_im:
        im_rgb = ImageOps.exif_transpose(raw_im).convert("RGB")
        w, h = im_rgb.size
        enriched: list[dict[str, Any]] = []
        for blk in blocks:
            in_bubble = bool(blk.get("in_bubble", True))
            x1 = max(0, min(w - 1, int(round(blk["x"] / 100.0 * w))))
            y1 = max(0, min(h - 1, int(round(blk["y"] / 100.0 * h))))
            x2 = max(x1 + 1, min(w, int(round((blk["x"] + blk["w"]) / 100.0 * w))))
            y2 = max(y1 + 1, min(h, int(round((blk["y"] + blk["h"]) / 100.0 * h))))
            bg, fg = sample_bubble_colors(im_rgb, (x1, y1, x2, y2), in_bubble)
            enriched.append(
                {
                    **blk,
                    "in_bubble": in_bubble,
                    "bg": bg,
                    "fg": fg,
                    "vertical": bool((y2 - y1) > (x2 - x1) * 1.15),
                }
            )
        return enriched


def parse_translation_blocks(raw_text: str) -> list[dict[str, Any]]:
    """Parse JSON translation response into percentage overlay blocks."""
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
        entry_blk = {
            "x": round(x, 2),
            "y": round(y, 2),
            "w": round(w, 2),
            "h": round(h, 2),
            "orig": orig,
            "trans": trans,
        }
        if "in_bubble" in item:
            entry_blk["in_bubble"] = bool(item.get("in_bubble"))
        blocks.append(entry_blk)
    return blocks


def _build_colloquial_llm_messages(texts: list[str], target_lang: str) -> list[dict[str, str]]:
    system_prompt = (
        f"你是一位精通漫画/轻小说本地化的翻译专家。请将用户提供的 JSON 字符串数组中的漫画对白"
        f"（已按本页阅读顺序排列）逐条翻译为自然、生动、口语化的{target_lang}。\n"
        f"要求：\n"
        f"1. 结合整页上下文保持语气、人称、敬语/口吻一致；\n"
        f"2. 用贴近真人说话习惯的短句，避免生硬机翻腔，适合填入漫画气泡；\n"
        f"3. 拟声词或叹词可做恰当本地化，不要添加解释、注释或多余文字；\n"
        f"4. 仅返回一个合法的 JSON 字符串数组，且元素数量与输入数组完全一致。"
    )
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": json.dumps(texts, ensure_ascii=False)},
    ]


def _extract_json_string_array(raw_content: str) -> list[str] | None:
    cleaned = raw_content.strip()
    fence = _FENCE_RE.search(cleaned)
    if fence:
        cleaned = fence.group(1).strip()
    parsed: Any = None
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        start = cleaned.find("[")
        end = cleaned.rfind("]")
        if start != -1 and end > start:
            try:
                parsed = json.loads(cleaned[start : end + 1])
            except json.JSONDecodeError:
                return None
    if isinstance(parsed, dict):
        for k in ("translations", "items", "result", "data"):
            if isinstance(parsed.get(k), list):
                parsed = parsed[k]
                break
    if not isinstance(parsed, list):
        return None
    return [str(x).strip() for x in parsed]


class TranslationService:
    """Manages two-layer translation config, ONNX OCR lifecycle, SQLite cache, and API calls."""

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
        self.onnx_ocr = OnnxMangaOcr(
            config.state_dir / "models" / "onnx",
            builtin_dir=config.builtin_models_dir,
        )
        self.user_fonts_dir = config.state_dir / "fonts"
        self.builtin_fonts_dir = config.builtin_fonts_dir
        self._download_task: asyncio.Task[Any] | None = None

    def get_typeset_font_name(self) -> str:
        return self.db.get_setting("translate_font", "").strip()

    def resolve_typeset_font_path(self) -> str | None:
        return find_cjk_font(
            self.get_typeset_font_name(),
            user_fonts_dir=self.user_fonts_dir,
            builtin_fonts_dir=self.builtin_fonts_dir,
        )

    def get_fonts_payload(self) -> dict[str, Any]:
        return {
            "selected": self.get_typeset_font_name(),
            "fonts": list_available_fonts(self.user_fonts_dir, self.builtin_fonts_dir),
        }

    async def _get_http_session(self) -> aiohttp.ClientSession:
        if self._http_session is None or self._http_session.closed:
            connector = aiohttp.TCPConnector(limit=8, ttl_dns_cache=300)
            self._http_session = aiohttp.ClientSession(connector=connector)
        return self._http_session

    def maybe_unload_idle_models(self) -> bool:
        return self.onnx_ocr.maybe_unload_idle()

    async def close(self) -> None:
        if self._download_task is not None and not self._download_task.done():
            self._download_task.cancel()
            try:
                await self._download_task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        self._download_task = None
        self.onnx_ocr.unload()
        if self._http_session is not None and not self._http_session.closed:
            await self._http_session.close()
        self._http_session = None

    def get_effective_config(self) -> TranslationConfig:
        raw_ocr_db = self.db.get_setting("translate_ocr_engine", "").strip()
        raw_legacy_db = self.db.get_setting("translate_engine", "").strip()
        raw_provider_db = self.db.get_setting("translate_mt_provider", "").strip()

        if raw_ocr_db:
            ocr_engine = _normalize_ocr_engine(raw_ocr_db)
        elif raw_legacy_db:
            ocr_engine = _normalize_ocr_engine(raw_legacy_db)
        elif self.config.translate_ocr_engine:
            ocr_engine = _normalize_ocr_engine(self.config.translate_ocr_engine)
        else:
            ocr_engine = _normalize_ocr_engine(self.config.translate_engine)

        if ocr_engine not in VALID_OCR_ENGINES:
            ocr_engine = "onnx"

        onnx_mode = (
            self.db.get_setting("translate_onnx_mode", self.config.translate_onnx_mode)
            .strip()
            .lower()
        )
        if onnx_mode not in VALID_ONNX_MODES:
            onnx_mode = "auto"

        charspot_tier = (
            self.db.get_setting("translate_charspot_tier", self.config.translate_charspot_tier)
            .strip()
            .lower()
        )
        if charspot_tier not in VALID_CHARSPOT_TIERS:
            charspot_tier = "auto"

        hf_endpoint = self.db.get_setting(
            "translate_hf_endpoint", self.config.translate_hf_endpoint
        ).strip()

        if raw_provider_db:
            provider = _normalize_mt_provider(raw_provider_db)
        else:
            provider = _normalize_mt_provider(self.config.translate_mt_provider)
        if provider not in VALID_MT_PROVIDERS:
            provider = "deeplx"

        return TranslationConfig(
            ocr_engine=ocr_engine,
            onnx_mode=onnx_mode,
            charspot_tier=charspot_tier,
            hf_endpoint=hf_endpoint,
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
                "engine": cfg.ocr_engine,
                "ocr_engine": cfg.ocr_engine,
                "target_lang": cfg.target_lang,
            }
        return {
            "enabled": cfg.enabled,
            "engine": cfg.ocr_engine,
            "ocr_engine": cfg.ocr_engine,
            "onnx_mode": cfg.onnx_mode,
            "charspot_tier": cfg.charspot_tier,
            "hf_endpoint": cfg.hf_endpoint,
            "onnx_status": self.onnx_ocr.get_status(cfg.onnx_mode, cfg.charspot_tier),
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
            "typeset_font": self.get_typeset_font_name(),
            "fonts": list_available_fonts(self.user_fonts_dir, self.builtin_fonts_dir),
        }

    def save_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        current = self.get_effective_config()
        if "ocr_engine" in payload:
            ocr_engine = _normalize_ocr_engine(str(payload["ocr_engine"]))
            if ocr_engine not in VALID_OCR_ENGINES:
                raise ValueError("不支持的识别引擎。")
        elif "engine" in payload:
            ocr_engine = _normalize_ocr_engine(str(payload["engine"]))
            if ocr_engine not in VALID_OCR_ENGINES:
                raise ValueError("不支持的识别引擎。")
        else:
            ocr_engine = current.ocr_engine

        onnx_mode = (
            str(payload.get("onnx_mode", current.onnx_mode)).strip().lower() or "auto"
        )
        if onnx_mode not in VALID_ONNX_MODES:
            raise ValueError("不支持的 ONNX 识别模式。")

        charspot_tier = (
            str(payload.get("charspot_tier", current.charspot_tier)).strip().lower() or "auto"
        )
        if charspot_tier not in VALID_CHARSPOT_TIERS:
            raise ValueError("不支持的日漫识别模型档位。")

        if "hf_endpoint" in payload:
            raw_hf = str(payload["hf_endpoint"]).strip()
            hf_endpoint = "" if not raw_hf else normalize_hf_endpoint(raw_hf)
        else:
            hf_endpoint = current.hf_endpoint

        if "mt_provider" in payload:
            mt_provider = _normalize_mt_provider(str(payload["mt_provider"]))
        else:
            mt_provider = current.mt_provider
        if mt_provider not in VALID_MT_PROVIDERS:
            raise ValueError("不支持的翻译提供方。")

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

        self.db.set_setting("translate_ocr_engine", ocr_engine)
        self.db.set_setting("translate_engine", ocr_engine)
        self.db.set_setting("translate_onnx_mode", onnx_mode)
        self.db.set_setting("translate_charspot_tier", charspot_tier)
        self.db.set_setting("translate_hf_endpoint", hf_endpoint)
        self.db.set_setting("translate_mt_provider", mt_provider)
        self.db.set_setting("translate_mt_base", mt_base)
        self.db.set_setting("translate_mt_app_id", mt_app_id)
        self.db.set_setting("translate_manga_base", manga_base)
        self.db.set_setting("translate_api_base", api_base)
        self.db.set_setting("translate_model", model)
        self.db.set_setting("translate_target_lang", target_lang)

        if "typeset_font" in payload:
            raw_font = Path(str(payload["typeset_font"] or "")).name.strip()
            if raw_font in (".", ".."):
                raw_font = ""
            self.db.set_setting("translate_font", raw_font[:128])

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

    def _cache_lang_key(self, cfg: TranslationConfig, lang: str) -> str:
        if cfg.ocr_engine == "manga_translator":
            return f"manga_translator:{lang}"
        if cfg.ocr_engine == "vision_llm":
            return f"vision_llm:{cfg.model}:{lang}"
        tier = self.onnx_ocr.resolve_charspot_tier(cfg.charspot_tier)
        return f"{cfg.ocr_engine}:{tier}:{cfg.mt_provider}:{lang}"

    def get_cached(self, book_key: str, page: int, cache_key: str) -> dict[str, Any] | None:
        row = self.db.execute(
            "SELECT blocks FROM translations WHERE book = ? AND page = ? AND target_lang = ?",
            (book_key, page, cache_key),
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
        self, book_key: str, page: int, cache_key: str, payload: dict[str, Any]
    ) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO translations VALUES(?, ?, ?, ?, ?)",
            (
                book_key,
                page,
                cache_key,
                json.dumps(payload, ensure_ascii=False),
                time.time(),
            ),
        )
        self.db.commit()

    def get_shared_cached_blocks(
        self, book_key: str, page: int, lang: str
    ) -> list[dict[str, Any]] | None:
        """Look up reusable OCR+translated blocks from the shared real-time cache."""
        cfg = self.get_effective_config()
        exact = self.get_cached(book_key, page, self._cache_lang_key(cfg, lang))
        if exact and exact.get("mode") == "blocks" and isinstance(exact.get("blocks"), list):
            return exact["blocks"]
        row = self.db.execute(
            "SELECT blocks FROM translations WHERE book = ? AND page = ? AND target_lang LIKE ? "
            "ORDER BY stamp DESC LIMIT 1",
            (book_key, page, f"%:{lang}"),
        ).fetchone()
        if not row:
            return None
        try:
            data = json.loads(row[0])
        except json.JSONDecodeError:
            return None
        if isinstance(data, list):
            return data
        if isinstance(data, dict) and data.get("mode") == "blocks" and isinstance(data.get("blocks"), list):
            return data["blocks"]
        return None

    def save_shared_blocks(
        self,
        book_key: str,
        page: int,
        lang: str,
        blocks: list[dict[str, Any]],
        cfg: TranslationConfig | None = None,
    ) -> None:
        """Persist blocks into the shared real-time cache so both views reuse them."""
        use_cfg = cfg or self.get_effective_config()
        self.save_cached(
            book_key,
            page,
            self._cache_lang_key(use_cfg, lang),
            {"mode": "blocks", "blocks": blocks},
        )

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
        timeout = aiohttp.ClientTimeout(total=60 if provider == "llm" else 20)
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
            return [
                str(item.get("dst") or "").strip()
                for item in (data.get("trans_result", []) if isinstance(data, dict) else [])
            ]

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

        if provider == "llm":
            base = (cfg.api_base or cfg.mt_base).rstrip("/")
            url = f"{base}/chat/completions"
            headers = {"Content-Type": "application/json"}
            key = cfg.api_key or cfg.mt_key
            if key:
                headers["Authorization"] = f"Bearer {key}"

            async def _call_llm_batch(batch: list[str]) -> list[str]:
                body = {
                    "model": cfg.model,
                    "temperature": 0.3,
                    "messages": _build_colloquial_llm_messages(batch, target_lang),
                }
                data = await self._paced_mt_json(
                    session,
                    "POST",
                    url,
                    "llm",
                    "大模型口语翻译",
                    headers=headers,
                    json=body,
                    timeout=timeout,
                )
                try:
                    raw_content = data["choices"][0]["message"]["content"]
                    if isinstance(raw_content, list):
                        raw_content = "".join(
                            part.get("text", "") for part in raw_content if isinstance(part, dict)
                        )
                    raw_text = str(raw_content).strip()
                except Exception as exc:
                    raise RuntimeError("大模型翻译返回格式无效。") from exc
                parsed = _extract_json_string_array(raw_text)
                if parsed is not None and len(parsed) == len(batch):
                    return parsed
                if len(batch) == 1:
                    cleaned = _FENCE_RE.sub(lambda m: m.group(1), raw_text).strip().strip('"')
                    return [cleaned]
                mid = len(batch) // 2
                left = await _call_llm_batch(batch[:mid])
                right = await _call_llm_batch(batch[mid:])
                return left + right

            return await _call_llm_batch(texts)

        raise ValueError("不支持的翻译提供方。")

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
        base = (cfg.api_base or cfg.mt_base).rstrip("/")
        url = f"{base}/chat/completions"
        headers = {"Content-Type": "application/json"}
        key = cfg.api_key or cfg.mt_key
        if key:
            headers["Authorization"] = f"Bearer {key}"
        body = {
            "model": cfg.model,
            "temperature": 0.2,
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
                logger.warning("Vision LLM HTTP %s: %s", resp.status, text)
                raise RuntimeError(f"视觉大模型返回错误（HTTP {resp.status}）。")
            data = await resp.json()

        try:
            content = data["choices"][0]["message"]["content"]
            if isinstance(content, list):
                content = "".join(
                    part.get("text", "") for part in content if isinstance(part, dict)
                )
        except Exception as exc:
            raise RuntimeError("视觉大模型返回格式无效。") from exc

        return parse_translation_blocks(str(content))

    async def translate_image_to_blocks(
        self, image_bytes: bytes, target_lang: str | None = None
    ) -> tuple[list[dict[str, Any]], TranslationConfig, str]:
        """Run OCR + translation (ONNX two-layer OR Vision LLM all-language mode)."""
        cfg = self.get_effective_config()
        lang = (target_lang or cfg.target_lang).strip() or cfg.target_lang
        if not cfg.enabled:
            raise ValueError("管理员尚未配置当前选中的翻译引擎或模型。")
        if cfg.ocr_engine == "vision_llm":
            image_b64, mime = await asyncio.to_thread(prepare_image_for_vision, image_bytes)
            raw_blocks = await self._call_vision_api(cfg, image_b64, mime, lang)
            blocks = await asyncio.to_thread(_enrich_vision_blocks, image_bytes, raw_blocks)
            return blocks, cfg, lang
        async with self._ocr_sem:
            regions = await asyncio.to_thread(
                self.onnx_ocr.run_ocr, image_bytes, cfg.onnx_mode, cfg.charspot_tier
            )
        if not regions:
            return [], cfg, lang
        translated = await self._translate_texts_mt(cfg, [r["orig"] for r in regions], lang)
        blocks = []
        for region, trans in zip(regions, translated):
            if trans:
                blocks.append({**region, "trans": trans})
        return blocks, cfg, lang

    async def _execute_translate_page(
        self,
        image_bytes: bytes,
        book_key: str,
        page: int,
        cfg: TranslationConfig,
        lang: str,
    ) -> dict[str, Any]:
        ocr_engine = cfg.ocr_engine
        cache_key = self._cache_lang_key(cfg, lang)
        async with self._limit:
            if ocr_engine == "manga_translator":
                result = await self._call_manga_translator(cfg, image_bytes, lang)
            else:
                blocks, _used_cfg, _used_lang = await self.translate_image_to_blocks(
                    image_bytes, target_lang=lang
                )
                result = {"mode": "blocks", "blocks": blocks}

        self.save_cached(book_key, page, cache_key, result)
        return {
            **result,
            "cached": False,
            "target_lang": lang,
            "engine": ocr_engine,
            "ocr_engine": ocr_engine,
            "mt_provider": (
                cfg.mt_provider
                if ocr_engine not in ("manga_translator", "vision_llm")
                else ""
            ),
        }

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
        ocr_engine = cfg.ocr_engine
        cache_key = self._cache_lang_key(cfg, lang)

        if not force:
            cached = self.get_cached(book_key, page, cache_key)
            if cached is not None:
                return {
                    **cached,
                    "cached": True,
                    "target_lang": lang,
                    "engine": ocr_engine,
                    "ocr_engine": ocr_engine,
                    "mt_provider": (
                        cfg.mt_provider
                        if ocr_engine not in ("manga_translator", "vision_llm")
                        else ""
                    ),
                }

        if not cfg.enabled:
            raise ValueError("管理员尚未配置当前选中的翻译提供方。")

        if force:
            return await self._execute_translate_page(image_bytes, book_key, page, cfg, lang)

        inflight_key = (book_key, page, cache_key, lang)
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

    async def handle_models_status(self, request: web.Request) -> web.Response:
        if not bool(request["u"]["admin"]):
            return fail("需要管理员权限。", 403)
        cfg = self.get_effective_config()
        mode = request.query.get("mode", cfg.onnx_mode).strip().lower() or cfg.onnx_mode
        tier = request.query.get("charspot_tier", cfg.charspot_tier).strip().lower() or cfg.charspot_tier
        return web.json_response(self.onnx_ocr.get_status(mode, tier))

    async def handle_models_download(self, request: web.Request) -> web.Response:
        if not bool(request["u"]["admin"]):
            return fail("需要管理员权限。", 403)
        try:
            payload = await request.json() if request.content_length else {}
            if not isinstance(payload, dict):
                raise ValueError("请求体必须是 JSON 对象。")
            cfg = self.get_effective_config()
            raw_groups = payload.get("groups")
            if isinstance(raw_groups, list):
                groups = [
                    str(g).strip().lower()
                    for g in raw_groups
                    if str(g).strip().lower() in MODEL_GROUPS
                ]
            else:
                mode = str(payload.get("mode", cfg.onnx_mode)).strip().lower() or cfg.onnx_mode
                tier = (
                    str(payload.get("charspot_tier", cfg.charspot_tier)).strip().lower()
                    or cfg.charspot_tier
                )
                ja_group = "charspot_small" if tier == "small" else "charspot_nano"
                if mode == "ja":
                    groups = ["detector", ja_group]
                elif mode == "multi":
                    groups = ["detector", "ppocrv5"]
                else:
                    groups = ["detector", ja_group, "ppocrv5"]
            if not groups:
                raise ValueError("未选择需要下载的模型。")
            raw_hf = str(payload.get("hf_endpoint", cfg.hf_endpoint)).strip()
            hf_endpoint = "" if not raw_hf else normalize_hf_endpoint(raw_hf)
            if "hf_endpoint" in payload:
                self.db.set_setting("translate_hf_endpoint", hf_endpoint)
        except ValueError as exc:
            return fail(str(exc), 400)

        if self._download_task is not None and not self._download_task.done():
            return web.json_response(
                self.onnx_ocr.get_status(cfg.onnx_mode, cfg.charspot_tier), status=202
            )

        async def _runner() -> None:
            session = await self._get_http_session()
            try:
                await self.onnx_ocr.download_models(session, groups=groups, hf_endpoint=hf_endpoint)
            except Exception:
                pass

        self._download_task = asyncio.create_task(_runner())
        await asyncio.sleep(0)
        return web.json_response(
            self.onnx_ocr.get_status(cfg.onnx_mode, cfg.charspot_tier), status=202
        )

    async def handle_models_delete(self, request: web.Request) -> web.Response:
        if not bool(request["u"]["admin"]):
            return fail("需要管理员权限。", 403)
        if self._download_task is not None and not self._download_task.done():
            return fail("模型正在下载中，请稍后再清理。", 409)
        try:
            payload = await request.json() if request.content_length else {}
            raw_groups = payload.get("groups") if isinstance(payload, dict) else None
            groups = (
                [
                    str(g).strip().lower()
                    for g in raw_groups
                    if str(g).strip().lower() in MODEL_GROUPS
                ]
                if isinstance(raw_groups, list)
                else None
            )
            status = self.onnx_ocr.delete_models(groups)
            return web.json_response(status)
        except Exception as exc:
            return fail(str(exc) or "清理模型失败。", 400)

    async def handle_fonts_list(self, request: web.Request) -> web.Response:
        if not bool(request["u"]["admin"]):
            return fail("需要管理员权限。", 403)
        return web.json_response(self.get_fonts_payload())

    async def handle_fonts_upload(self, request: web.Request) -> web.Response:
        if not bool(request["u"]["admin"]):
            return fail("需要管理员权限。", 403)
        try:
            reader = await request.multipart()
            file_part = None
            async for part in reader:
                if part.name == "file":
                    file_part = part
                    break
            if file_part is None:
                raise ValueError("请选择要上传的字体文件（.ttf / .otf / .ttc）。")
            filename = file_part.filename or ""
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = await file_part.read_chunk(256 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_FONT_BYTES:
                    raise ValueError("字体文件不能超过 40 MB。")
                chunks.append(chunk)
            data = b"".join(chunks)
            safe_name = validate_font_bytes(data, filename)
            self.user_fonts_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            dest = self.user_fonts_dir / safe_name
            tmp = dest.with_suffix(dest.suffix + ".part")
            tmp.write_bytes(data)
            os.replace(tmp, dest)
            self.db.set_setting("translate_font", safe_name)
            return web.json_response({"ok": True, "name": safe_name, **self.get_fonts_payload()})
        except ValueError as exc:
            return fail(str(exc), 400)
        except Exception as exc:
            logger.warning("Font upload failed: %s", exc)
            return fail("字体上传失败，请重试。", 400)

    async def handle_fonts_delete(self, request: web.Request) -> web.Response:
        if not bool(request["u"]["admin"]):
            return fail("需要管理员权限。", 403)
        try:
            payload = await request.json()
            name = Path(str(payload.get("name", ""))).name.strip()
            if not name or name in (".", ".."):
                raise ValueError("请指定要删除的字体。")
            target = self.user_fonts_dir / name
            if not target.is_file():
                raise ValueError("只能删除用户上传的自定义字体（内置字体不可删除）。")
            target.unlink(missing_ok=True)
            if self.get_typeset_font_name() == name:
                self.db.set_setting("translate_font", "")
            return web.json_response({"ok": True, **self.get_fonts_payload()})
        except ValueError as exc:
            return fail(str(exc), 400)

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
        cache_key = self._cache_lang_key(cfg, lang)
        result = {"mode": "blocks", "blocks": cleaned}
        self.save_cached(key, page, cache_key, result)
        return web.json_response(
            {
                **result,
                "cached": True,
                "target_lang": lang,
                "engine": cfg.ocr_engine,
                "ocr_engine": cfg.ocr_engine,
                "mt_provider": cfg.mt_provider if cfg.ocr_engine != "manga_translator" else "",
            }
        )
