"""Multi-engine comic translation: local OCR + MT API, manga-image-translator, and Vision LLM."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import logging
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
from PIL import Image, ImageOps

from moyu.accounts import fail
from moyu.config import Config
from moyu.db import Database
from moyu.library import Library

logger = logging.getLogger("moyu.translate")

VALID_ENGINES = ("ocr_mt", "manga_translator", "vision_llm")
VALID_MT_PROVIDERS = ("deeplx", "deepl", "libretranslate", "baidu", "google", "openai_text")

_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)
_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")
_OCR_LANG_RE = re.compile(r"^[A-Za-z0-9_+-]{2,64}$")


def _clamp(value: float, low: float = 0.0, high: float = 100.0) -> float:
    return max(low, min(high, value))


def _validate_http_url(url: str, label: str = "API 地址") -> str:
    cleaned = url.strip()
    if not cleaned:
        return ""
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"{label}必须以 http:// 或 https:// 开头。")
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


def parse_tesseract_tsv(
    tsv_text: str, img_w: int, img_h: int, min_conf: float = 25.0
) -> list[dict[str, Any]]:
    """Group Tesseract TSV words into paragraph-level percentage bounding boxes."""
    if img_w <= 0 or img_h <= 0:
        return []
    lines = tsv_text.splitlines()
    if len(lines) < 2:
        return []

    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for row in lines[1:]:
        cols = row.split("\t")
        if len(cols) < 12:
            continue
        level, _page, block_num, par_num = cols[0], cols[1], cols[2], cols[3]
        if level != "5":
            continue
        text = cols[11].strip()
        if not text:
            continue
        try:
            conf = float(cols[10])
            left = int(cols[6])
            top = int(cols[7])
            width = int(cols[8])
            height = int(cols[9])
        except ValueError:
            continue
        if conf < min_conf or width <= 0 or height <= 0:
            continue

        key = (block_num, par_num)
        grp = groups.get(key)
        if grp is None:
            groups[key] = {
                "x1": left,
                "y1": top,
                "x2": left + width,
                "y2": top + height,
                "tokens": [text],
            }
        else:
            grp["x1"] = min(grp["x1"], left)
            grp["y1"] = min(grp["y1"], top)
            grp["x2"] = max(grp["x2"], left + width)
            grp["y2"] = max(grp["y2"], top + height)
            grp["tokens"].append(text)

    blocks: list[dict[str, Any]] = []
    for grp in groups.values():
        orig = _join_tokens(grp["tokens"])
        if not orig:
            continue
        x = _clamp(grp["x1"] / img_w * 100.0, 0.0, 98.0)
        y = _clamp(grp["y1"] / img_h * 100.0, 0.0, 98.0)
        w = _clamp((grp["x2"] - grp["x1"]) / img_w * 100.0, 3.0, 100.0 - x)
        h = _clamp((grp["y2"] - grp["y1"]) / img_h * 100.0, 2.5, 100.0 - y)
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
    return blocks


def run_local_ocr(image_bytes: bytes, ocr_lang: str) -> list[dict[str, Any]]:
    """Run local Tesseract OCR returning grouped text regions with bbox percentages."""
    exe = shutil.which("tesseract")
    if not exe:
        raise ValueError(
            "未检测到本地 Tesseract OCR（Docker 镜像已内置；裸机部署请安装 tesseract-ocr 与对应语言包）。"
        )
    lang = ocr_lang.strip() or "jpn+jpn_vert+eng"
    if not _OCR_LANG_RE.match(lang):
        raise ValueError("OCR 语言包参数无效。")

    with Image.open(io.BytesIO(image_bytes)) as im:
        im = ImageOps.exif_transpose(im).convert("RGB")
        img_w, img_h = im.size
        with tempfile.TemporaryDirectory() as tmp:
            img_path = Path(tmp) / "page.png"
            im.save(img_path, "PNG")
            proc = subprocess.run(
                [exe, str(img_path), "stdout", "-l", lang, "--psm", "6", "tsv"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            if proc.returncode != 0:
                err_line = (proc.stderr or "").strip().splitlines()
                detail = err_line[0][:120] if err_line else "OCR failed"
                raise RuntimeError(f"Tesseract OCR 失败：{detail}")
            return parse_tesseract_tsv(proc.stdout, img_w, img_h)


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

    def __init__(self, db: Database, config: Config) -> None:
        self.db = db
        self.config = config
        self._limit = asyncio.Semaphore(2)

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

    async def _translate_texts_mt(
        self, cfg: TranslationConfig, texts: list[str], target_lang: str
    ) -> list[str]:
        if not texts:
            return []
        provider = cfg.mt_provider
        timeout = aiohttp.ClientTimeout(total=45)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            if provider == "deeplx":
                url = cfg.mt_base
                code = map_target_lang(target_lang, "deeplx")
                headers = {"Content-Type": "application/json"}
                if cfg.mt_key:
                    headers["Authorization"] = f"Bearer {cfg.mt_key}"
                out: list[str] = []
                for text in texts:
                    body = {"text": text, "source_lang": "auto", "target_lang": code}
                    async with session.post(url, headers=headers, json=body) as resp:
                        if resp.status >= 400:
                            raise RuntimeError(f"DeepLX 返回错误（HTTP {resp.status}）。")
                        data = await resp.json()
                        out.append(str(data.get("data") or "").strip())
                return out

            if provider == "deepl":
                url = cfg.mt_base or "https://api-free.deepl.com/v2/translate"
                code = map_target_lang(target_lang, "deepl")
                headers = {
                    "Authorization": f"DeepL-Auth-Key {cfg.mt_key}",
                    "Content-Type": "application/json",
                }
                body = {"text": texts, "target_lang": code}
                async with session.post(url, headers=headers, json=body) as resp:
                    if resp.status >= 400:
                        raise RuntimeError(f"DeepL 返回错误（HTTP {resp.status}）。")
                    data = await resp.json()
                    items = data.get("translations", [])
                    return [str(item.get("text") or "").strip() for item in items]

            if provider == "libretranslate":
                url = cfg.mt_base
                code = map_target_lang(target_lang, "libretranslate")
                out = []
                for text in texts:
                    body: dict[str, Any] = {"q": text, "source": "auto", "target": code}
                    if cfg.mt_key:
                        body["api_key"] = cfg.mt_key
                    async with session.post(url, json=body) as resp:
                        if resp.status >= 400:
                            raise RuntimeError(f"LibreTranslate 返回错误（HTTP {resp.status}）。")
                        data = await resp.json()
                        out.append(str(data.get("translatedText") or "").strip())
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
                async with session.post(url, data=params) as resp:
                    if resp.status >= 400:
                        raise RuntimeError(f"百度翻译返回错误（HTTP {resp.status}）。")
                    data = await resp.json()
                    if "error_code" in data:
                        raise RuntimeError(
                            f"百度翻译错误 {data['error_code']}: {data.get('error_msg', '')}"
                        )
                    results = [str(item.get("dst") or "").strip() for item in data.get("trans_result", [])]
                    return results

            if provider == "google":
                url = cfg.mt_base or "https://translate.googleapis.com/translate_a/single"
                code = map_target_lang(target_lang, "google")
                out = []
                for text in texts:
                    params = {"client": "gtx", "sl": "auto", "tl": code, "dt": "t", "q": text}
                    async with session.get(url, params=params) as resp:
                        if resp.status >= 400:
                            raise RuntimeError(f"Google 机翻返回错误（HTTP {resp.status}）。")
                        data = await resp.json(content_type=None)
                        translated = "".join(
                            str(seg[0]) for seg in (data[0] or []) if seg and seg[0]
                        )
                        out.append(translated.strip())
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
                async with session.post(url, headers=headers, json=body) as resp:
                    if resp.status >= 400:
                        raise RuntimeError(f"文本翻译模型返回错误（HTTP {resp.status}）。")
                    data = await resp.json()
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
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, data=form) as resp:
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
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, headers=headers, json=body) as resp:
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

        async with self._limit:
            if engine == "ocr_mt":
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
                cleaned.append(
                    {
                        "x": round(x, 2),
                        "y": round(y, 2),
                        "w": round(w, 2),
                        "h": round(h, 2),
                        "orig": orig,
                        "trans": trans[:1000],
                    }
                )
        except Exception as exc:
            return fail(str(exc) or "无效的译文数据。", 400)

        cfg = self.get_effective_config()
        lang = str(payload.get("target_lang") or cfg.target_lang).strip()[:32] or cfg.target_lang
        result = {"mode": "blocks", "blocks": cleaned}
        self.save_cached(key, page, cfg.engine, lang, result)
        return web.json_response(
            {**result, "cached": True, "target_lang": lang, "engine": cfg.engine}
        )
