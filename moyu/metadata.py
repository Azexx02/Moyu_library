"""Comic metadata parser: filename heuristics, ComicInfo.xml, and info.json."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from lxml import etree as ET

_ARCHIVE_SUFFIX_RE = re.compile(r"\.(?:zip|cbz|rar|cbr|7z|cb7)$", re.IGNORECASE)
_LEADING_ID_RE = re.compile(r"^\d{4,}\s*-\s*")
_LEADING_EVENT_AUTHOR_RE = re.compile(
    r"^(?:\([^)]*\)\s*)?[\[【]([^\]】]+)[\]】]\s*(.+)$"
)
_BRACKET_TAG_RE = re.compile(r"[\[【]([^\]】]+)[\]】]|\(([^)]+)\)|（([^）]+)）")

_LANG_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "中文",
        re.compile(
            r"(?:中国翻訳|中国語|中文|汉化|漢化|简体|繁体|繁體|中字|chinese|\bchs\b|\bcht\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "日本語",
        re.compile(
            r"(?:日本語|日文|生肉|japanese|\braw\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "English",
        re.compile(r"(?:english|英文|英訳|\beng\b)", re.IGNORECASE),
    ),
    (
        "한국어",
        re.compile(r"(?:한국어|韓国語|韩文|korean|\bkor\b)", re.IGNORECASE),
    ),
    (
        "Español",
        re.compile(
            r"(?:español|espanol|spanish|スペイン語|西班牙语|西班牙文|\besp\b|\bspa\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "Français",
        re.compile(
            r"(?:français|francais|french|フランス語|法语|法文|\bfra\b|\bfre\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "Deutsch",
        re.compile(
            r"(?:deutsch|german|ドイツ語|德语|德文|\bger\b|\bdeu\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "Русский",
        re.compile(
            r"(?:русский|russian|ロシア語|俄语|俄文|\brus\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "Português",
        re.compile(
            r"(?:português|portugues|portuguese|ポルトガル語|葡萄牙语|葡语|\bpor\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "Italiano",
        re.compile(
            r"(?:italiano|italian|イタリア語|意大利语|\bita\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "ไทย",
        re.compile(
            r"(?:ภาษาไทย|ไทย|thai|タイ語|泰语|泰文|\btha\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "Tiếng Việt",
        re.compile(
            r"(?:tiếng việt|tieng viet|vietnamese|ベトナム語|越南语|越语|\bvie\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "Polski",
        re.compile(
            r"(?:polski|polish|ポーランド語|波兰语|\bpol\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "Bahasa Indonesia",
        re.compile(
            r"(?:bahasa indonesia|indonesian|インドネシア語|印尼语|\bind\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "Türkçe",
        re.compile(
            r"(?:türkçe|turkce|turkish|トルコ語|土耳其语|\btur\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "Українська",
        re.compile(
            r"(?:українська|ukrainian|ウクライナ語|乌克兰语|\bukr\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "العربية",
        re.compile(
            r"(?:العربية|arabic|アラビア語|阿拉伯语|\bara\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "无字",
        re.compile(r"(?:textless|无字|無字)", re.IGNORECASE),
    ),
)

_AUX_TAG_RE = re.compile(
    r"^(?:"
    r"dl版|digital|web版|無修正|无修正|decensored|uncensored|censored|"
    r"中国翻訳|中国語|中文|汉化|漢化|简体|繁体|繁體|中字|chinese|chs|cht|zh|cn|"
    r"日本語|日文|生肉|japanese|jp|ja|raw|"
    r"english|英文|英訳|eng|en|"
    r"한국어|韓国語|韩文|korean|kr|ko|"
    r"español|espanol|spanish|esp|spa|es|es-es|es-mx|"
    r"français|francais|french|fra|fre|fr|"
    r"deutsch|german|ger|deu|de|"
    r"русский|russian|rus|ru|"
    r"português|portugues|portuguese|por|pt|pt-br|"
    r"italiano|italian|ita|it|"
    r"ภาษาไทย|ไทย|thai|tha|th|"
    r"tiếng việt|tieng viet|vietnamese|vie|vi|vn|"
    r"polski|polish|pol|pl|"
    r"bahasa indonesia|indonesian|ind|id|"
    r"türkçe|turkce|turkish|tur|tr|"
    r"українська|ukrainian|ukr|uk|"
    r"العربية|arabic|ara|ar|"
    r"textless|无字|無字|"
    r".*汉化组?|.*漢化組?|.*翻訳|.*翻译|个人汉化|個人漢化|機翻|机翻|ai翻訳"
    r")$",
    re.IGNORECASE,
)

_KANA_RE = re.compile(r"[\u3040-\u30ff]")
_HANGUL_RE = re.compile(r"[\uac00-\ud7af]")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_CYRILLIC_RE = re.compile(r"[\u0400-\u04ff]")
_THAI_RE = re.compile(r"[\u0e00-\u0e7f]")
_ARABIC_RE = re.compile(r"[\u0600-\u06ff]")
_VIET_RE = re.compile(r"[ăâđêôơưĂÂĐÊÔƠƯ]")
_SPANISH_CHAR_RE = re.compile(r"[ñÑ¿¡]")
_LATIN_RE = re.compile(r"[A-Za-z]")

_ISO_LANG_MAP = {
    "zh": "中文",
    "zh-cn": "中文",
    "zh-tw": "中文",
    "zh-hk": "中文",
    "zh-hans": "中文",
    "zh-hant": "中文",
    "chs": "中文",
    "cht": "中文",
    "cn": "中文",
    "chinese": "中文",
    "ja": "日本語",
    "jp": "日本語",
    "jpn": "日本語",
    "japanese": "日本語",
    "en": "English",
    "eng": "English",
    "english": "English",
    "ko": "한국어",
    "kr": "한국어",
    "kor": "한국어",
    "korean": "한국어",
    "es": "Español",
    "es-es": "Español",
    "es-mx": "Español",
    "es-419": "Español",
    "esp": "Español",
    "spa": "Español",
    "spanish": "Español",
    "espanol": "Español",
    "español": "Español",
    "fr": "Français",
    "fr-fr": "Français",
    "fra": "Français",
    "fre": "Français",
    "french": "Français",
    "francais": "Français",
    "français": "Français",
    "de": "Deutsch",
    "de-de": "Deutsch",
    "ger": "Deutsch",
    "deu": "Deutsch",
    "german": "Deutsch",
    "deutsch": "Deutsch",
    "ru": "Русский",
    "rus": "Русский",
    "russian": "Русский",
    "русский": "Русский",
    "pt": "Português",
    "pt-br": "Português",
    "pt-pt": "Português",
    "por": "Português",
    "portuguese": "Português",
    "portugues": "Português",
    "português": "Português",
    "it": "Italiano",
    "ita": "Italiano",
    "italian": "Italiano",
    "italiano": "Italiano",
    "th": "ไทย",
    "tha": "ไทย",
    "thai": "ไทย",
    "vi": "Tiếng Việt",
    "vn": "Tiếng Việt",
    "vie": "Tiếng Việt",
    "vietnamese": "Tiếng Việt",
    "pl": "Polski",
    "pol": "Polski",
    "polish": "Polski",
    "polski": "Polski",
    "id": "Bahasa Indonesia",
    "ind": "Bahasa Indonesia",
    "indonesian": "Bahasa Indonesia",
    "tr": "Türkçe",
    "tur": "Türkçe",
    "turkish": "Türkçe",
    "turkce": "Türkçe",
    "türkçe": "Türkçe",
    "uk": "Українська",
    "ukr": "Українська",
    "ukrainian": "Українська",
    "українська": "Українська",
    "ar": "العربية",
    "ara": "العربية",
    "arabic": "العربية",
    "العربية": "العربية",
    "textless": "无字",
    "无字": "无字",
    "無字": "无字",
}

_SKIP_LANG_TOKENS = frozenset({"translated", "rewrite", "speechless"})

MAX_SCRAPED_TAGS = 20
MAX_TAG_LEN = 24


@dataclass
class ParsedMeta:
    """Auto-extracted metadata derived from a comic folder or archive name."""

    title: str
    author: str = ""
    lang: str = ""
    intro: str = ""
    tags: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "author": self.author,
            "lang": self.lang,
            "intro": self.intro,
            "tags": list(self.tags),
        }


def detect_language_from_text(text: str) -> str:
    """Infer language using Unicode script heuristics."""
    if _KANA_RE.search(text):
        return "日本語"
    if _HANGUL_RE.search(text):
        return "한국어"
    if _CJK_RE.search(text):
        return "中文"
    if _CYRILLIC_RE.search(text):
        return "Русский"
    if _THAI_RE.search(text):
        return "ไทย"
    if _ARABIC_RE.search(text):
        return "العربية"
    if _VIET_RE.search(text):
        return "Tiếng Việt"
    if _SPANISH_CHAR_RE.search(text):
        return "Español"
    if _LATIN_RE.search(text):
        return "English"
    return ""


def _normalize_lang(raw: str) -> str:
    token = raw.strip().lower()
    if not token:
        return ""
    if token in _ISO_LANG_MAP:
        return _ISO_LANG_MAP[token]
    return _match_lang_tag(token) or raw.strip()[:32]


def _clean_tags(raw_tags: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for tag in raw_tags:
        cleaned = str(tag).strip()
        if not cleaned or len(cleaned) > MAX_TAG_LEN or "\x00" in cleaned:
            continue
        if cleaned in seen:
            continue
        seen.add(cleaned)
        out.append(cleaned)
        if len(out) >= MAX_SCRAPED_TAGS:
            break
    return out


def _match_lang_tag(token: str) -> str:
    cleaned = token.strip().lower()
    if not cleaned:
        return ""
    if cleaned in _ISO_LANG_MAP:
        return _ISO_LANG_MAP[cleaned]
    for lang, pattern in _LANG_RULES:
        if pattern.search(token):
            return lang
    return ""


def parse_comic_name(raw_name: str) -> ParsedMeta:
    """Parse comic title, author/circle, and language from a directory/archive name."""
    cleaned = _ARCHIVE_SUFFIX_RE.sub("", raw_name.strip())
    cleaned = _LEADING_ID_RE.sub("", cleaned).strip()
    if not cleaned:
        return ParsedMeta(title=raw_name.strip())

    author = ""
    body = cleaned
    match = _LEADING_EVENT_AUTHOR_RE.match(cleaned)
    if match:
        author = match.group(1).strip()
        body = match.group(2).strip()

    lang = ""
    for tag_match in _BRACKET_TAG_RE.finditer(body):
        token = (tag_match.group(1) or tag_match.group(2) or tag_match.group(3) or "").strip()
        if not lang:
            lang = _match_lang_tag(token)
    if not lang:
        for tag_match in _BRACKET_TAG_RE.finditer(cleaned):
            token = (tag_match.group(1) or tag_match.group(2) or tag_match.group(3) or "").strip()
            if not lang:
                lang = _match_lang_tag(token)

    def _strip_aux(tag_match: re.Match[str]) -> str:
        token = (tag_match.group(1) or tag_match.group(2) or tag_match.group(3) or "").strip()
        if not token:
            return tag_match.group(0)
        if _AUX_TAG_RE.match(token) or _match_lang_tag(token):
            return " "
        return tag_match.group(0)

    title = _BRACKET_TAG_RE.sub(_strip_aux, body)
    title = re.sub(r"\s{2,}", " ", title).strip(" -_·")
    if not title:
        title = body or cleaned

    if not lang:
        lang = detect_language_from_text(title)

    return ParsedMeta(title=title, author=author, lang=lang)


def parse_comicinfo_xml(raw: bytes) -> dict[str, Any]:
    """Parse ComicRack-compatible ``ComicInfo.xml`` safely."""
    parser = ET.XMLParser(resolve_entities=False, no_network=True)
    root = ET.fromstring(raw, parser)

    def _get(name: str) -> str:
        vals = root.xpath(f"./*[local-name()='{name}']/text()")
        return str(vals[0]).strip() if vals and vals[0] else ""

    title = _get("Title") or _get("Series")
    author = _get("Writer") or _get("Penciller") or _get("Author")
    intro = _get("Summary")[:1200]
    lang = _normalize_lang(_get("LanguageISO"))

    raw_tags: list[str] = []
    for field_name in ("Tags", "Genre"):
        val = _get(field_name)
        if val:
            raw_tags.extend(re.split(r"[,，;；/]", val))

    return {
        "title": title[:200],
        "author": author[:100],
        "intro": intro,
        "lang": lang,
        "tags": _clean_tags(raw_tags),
    }


def parse_info_json(raw: bytes) -> dict[str, Any]:
    """Parse EHViewer / gallery-dl / LANraragi style ``info.json``."""
    data = json.loads(raw.decode("utf-8", errors="replace"))
    if isinstance(data, dict) and isinstance(data.get("gallery_info"), dict):
        data = data["gallery_info"]
    if not isinstance(data, dict):
        return {}

    title = str(data.get("title_jpn") or data.get("title") or "").strip()[:200]
    intro = str(data.get("summary") or data.get("description") or "").strip()[:1200]

    raw_lang = data.get("language") or data.get("lang") or ""
    lang = _normalize_lang(str(raw_lang)) if isinstance(raw_lang, str) else ""

    author = ""
    for key in ("artist", "author", "circle"):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            author = val.strip()[:100]
            break
        if isinstance(val, list) and val:
            author = ", ".join(str(v).strip() for v in val[:3] if str(v).strip())[:100]
            break

    raw_tags: list[str] = []
    tags_val = data.get("tags")
    if isinstance(tags_val, list):
        for entry in tags_val:
            if isinstance(entry, str):
                if ":" in entry:
                    ns, tag_name = entry.split(":", 1)
                    if ns.strip().lower() == "artist" and not author:
                        author = tag_name.strip()[:100]
                    elif ns.strip().lower() == "language" and not lang:
                        val_low = tag_name.strip().lower()
                        if val_low not in _SKIP_LANG_TOKENS:
                            lang = _normalize_lang(tag_name)
                    else:
                        raw_tags.append(tag_name.strip())
                else:
                    raw_tags.append(entry.strip())
    elif isinstance(tags_val, dict):
        for ns, entries in tags_val.items():
            if not isinstance(entries, list):
                continue
            ns_low = str(ns).strip().lower()
            if ns_low == "artist" and not author and entries:
                author = str(entries[0]).strip()[:100]
            elif ns_low == "language" and not lang:
                for entry in entries:
                    val = str(entry).strip()
                    if val and val.lower() not in _SKIP_LANG_TOKENS:
                        lang = _normalize_lang(val)
                        break
            else:
                raw_tags.extend(str(t).strip() for t in entries)

    return {
        "title": title,
        "author": author,
        "intro": intro,
        "lang": lang,
        "tags": _clean_tags(raw_tags),
    }


def merge_parsed_meta(
    base: ParsedMeta, extra: dict[str, Any] | None
) -> dict[str, Any]:
    """Merge filename-parsed defaults with scraped ComicInfo.xml / info.json."""
    merged = base.to_dict()
    if not extra:
        return merged
    if extra.get("title"):
        merged["title"] = extra["title"]
    if extra.get("author"):
        merged["author"] = extra["author"]
    if extra.get("lang"):
        merged["lang"] = extra["lang"]
    if extra.get("intro"):
        merged["intro"] = extra["intro"]
    if extra.get("tags"):
        merged["tags"] = extra["tags"]
    return merged
