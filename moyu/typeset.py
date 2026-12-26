"""Full-page LaMa erasure and adaptive vertical/horizontal manga typesetting."""

from __future__ import annotations

import glob
import io
import re
from pathlib import Path
from typing import Any, Callable

from PIL import Image, ImageDraw, ImageFont, ImageOps, features

BUILTIN_FONT_NAME = "LXGWMarkerGothic-Regular.ttf"
FONT_EXTS = frozenset({".ttf", ".otf", ".ttc"})
MAX_FONT_BYTES = 40 * 1024 * 1024
_FONT_MAGICS = (b"\x00\x01\x00\x00", b"OTTO", b"ttcf", b"true")
_SAFE_FONT_NAME_RE = re.compile(r"[^A-Za-z0-9._\-\u4e00-\u9fff]+")

_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")
_HEX_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_HAS_WEBP = bool(features.check("webp"))

_VERT_PUNCT_MAP = str.maketrans(
    {
        "—": "︱",
        "–": "︱",
        "-": "︱",
        "ー": "︱",
        "…": "︙",
        "「": "﹁",
        "」": "﹂",
        "『": "﹃",
        "』": "﹄",
        "（": "︵",
        "）": "︶",
        "(": "︵",
        ")": "︶",
        "【": "︻",
        "】": "︼",
        "《": "︽",
        "》": "︾",
        "〈": "︿",
        "〉": "﹀",
        "～": "｜",
        "~": "｜",
        "：": "︓",
        ":": "︓",
        "；": "︔",
        ";": "︔",
    }
)


def sanitize_font_filename(filename: str) -> str:
    base = Path(filename or "").name.strip()
    if not base:
        raise ValueError("字体文件名不能为空。")
    ext = Path(base).suffix.lower()
    if ext not in FONT_EXTS:
        raise ValueError("仅支持上传 .ttf / .otf / .ttc 格式的字体文件。")
    stem = _SAFE_FONT_NAME_RE.sub("_", Path(base).stem).strip("._-")[:64]
    if not stem:
        stem = "custom_font"
    return f"{stem}{ext}"


def validate_font_bytes(data: bytes, filename: str) -> str:
    """Validate uploaded font extension, size, and SFNT/TTC magic header."""
    safe_name = sanitize_font_filename(filename)
    if len(data) <= 1024:
        raise ValueError("字体文件过小或已损坏。")
    if len(data) > MAX_FONT_BYTES:
        raise ValueError("字体文件不能超过 40 MB。")
    if data[:4] not in _FONT_MAGICS:
        raise ValueError("无效的字体文件头（仅支持 TrueType / OpenType / TTC）。")
    return safe_name


def _font_display_label(name: str, is_builtin: bool) -> str:
    if name == BUILTIN_FONT_NAME:
        return "霞鹜漫黑（内置漫画字体）"
    return f"{name}（内置）" if is_builtin else name


def list_available_fonts(
    user_fonts_dir: Path | None = None,
    builtin_fonts_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """List user-uploaded and built-in fonts available for baked manga typesetting."""
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    if user_fonts_dir and user_fonts_dir.is_dir():
        for p in sorted(user_fonts_dir.iterdir(), key=lambda x: x.name.lower()):
            if p.is_file() and p.suffix.lower() in FONT_EXTS and not p.name.startswith("."):
                seen.add(p.name)
                items.append(
                    {
                        "name": p.name,
                        "label": _font_display_label(p.name, False),
                        "builtin": False,
                        "size_mb": round(p.stat().st_size / (1024 * 1024), 2),
                    }
                )
    if builtin_fonts_dir and builtin_fonts_dir.is_dir():
        for p in sorted(builtin_fonts_dir.iterdir(), key=lambda x: x.name.lower()):
            if (
                p.is_file()
                and p.suffix.lower() in FONT_EXTS
                and not p.name.startswith(".")
                and p.name not in seen
            ):
                items.append(
                    {
                        "name": p.name,
                        "label": _font_display_label(p.name, True),
                        "builtin": True,
                        "size_mb": round(p.stat().st_size / (1024 * 1024), 2),
                    }
                )
    return items


def find_cjk_font(
    preferred: str = "",
    *,
    user_fonts_dir: Path | None = None,
    builtin_fonts_dir: Path | None = None,
) -> str | None:
    """Resolve typesetting font path: preferred > user-uploaded > built-in LXGW > system CJK."""
    pref = Path(preferred).name.strip() if preferred else ""
    if pref and pref not in (".", ".."):
        if user_fonts_dir:
            cand = user_fonts_dir / pref
            if cand.is_file():
                return str(cand)
        if builtin_fonts_dir:
            cand = builtin_fonts_dir / pref
            if cand.is_file():
                return str(cand)

    if user_fonts_dir and user_fonts_dir.is_dir():
        uploaded = sorted(
            (p for p in user_fonts_dir.iterdir() if p.is_file() and p.suffix.lower() in FONT_EXTS and not p.name.startswith(".")),
            key=lambda x: x.name.lower(),
        )
        if uploaded:
            return str(uploaded[0])

    if builtin_fonts_dir and builtin_fonts_dir.is_dir():
        lxgw = builtin_fonts_dir / BUILTIN_FONT_NAME
        if lxgw.is_file():
            return str(lxgw)
        bundled = sorted(
            (p for p in builtin_fonts_dir.iterdir() if p.is_file() and p.suffix.lower() in FONT_EXTS and not p.name.startswith(".")),
            key=lambda x: x.name.lower(),
        )
        if bundled:
            return str(bundled[0])

    fixed_candidates = (
        "C:/Windows/Fonts/msyh.ttc",
        "C:/Windows/Fonts/msyhbd.ttc",
        "C:/Windows/Fonts/simhei.ttf",
        "C:/Windows/Fonts/simsun.ttc",
        "/System/Library/Fonts/PingFang.ttc",
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Medium.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    )
    for p in fixed_candidates:
        if Path(p).is_file():
            return p
    for pattern in (
        "/usr/share/fonts/**/*LXGW*.*",
        "/usr/share/fonts/**/*Noto*CJK*.*",
        "/usr/share/fonts/**/*SourceHan*.*",
        "/usr/share/fonts/**/*DroidSansFallback*.*",
    ):
        matches = sorted(glob.glob(pattern, recursive=True))
        if matches:
            return matches[0]
    return None


def _load_font(size: int, font_path: str | None) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    px = max(10, int(size))
    if font_path:
        try:
            return ImageFont.truetype(font_path, px)
        except OSError:
            pass
    try:
        return ImageFont.load_default(size=px)
    except TypeError:
        return ImageFont.load_default()


def _parse_hex(color: str | None, default: tuple[int, int, int]) -> tuple[int, int, int]:
    if color and _HEX_RE.match(color.strip()):
        c = color.strip()
        return int(c[1:3], 16), int(c[3:5], 16), int(c[5:7], 16)
    return default


def _is_dark_rgb(rgb: tuple[int, int, int]) -> bool:
    return (rgb[0] * 299 + rgb[1] * 587 + rgb[2] * 114) // 1000 < 128


def _pct_to_px_box(blk: dict[str, Any], img_w: int, img_h: int) -> tuple[int, int, int, int]:
    x = float(blk.get("x", 0.0))
    y = float(blk.get("y", 0.0))
    w = float(blk.get("w", 0.0))
    h = float(blk.get("h", 0.0))
    x1 = max(0, min(img_w - 1, int(round(x / 100.0 * img_w))))
    y1 = max(0, min(img_h - 1, int(round(y / 100.0 * img_h))))
    x2 = max(x1 + 1, min(img_w, int(round((x + w) / 100.0 * img_w))))
    y2 = max(y1 + 1, min(img_h, int(round((y + h) / 100.0 * img_h))))
    return x1, y1, x2, y2


def build_text_mask(
    img_size: tuple[int, int], blocks: list[dict[str, Any]], expand_px: int = 4
) -> Image.Image:
    """Build a single full-page binary ``L`` mask covering all translated blocks."""
    w, h = img_size
    mask = Image.new("L", (w, h), 0)
    draw = ImageDraw.Draw(mask)
    for blk in blocks:
        if not str(blk.get("trans", "")).strip():
            continue
        x1, y1, x2, y2 = _pct_to_px_box(blk, w, h)
        ex1 = max(0, x1 - expand_px)
        ey1 = max(0, y1 - expand_px)
        ex2 = min(w - 1, x2 + expand_px)
        ey2 = min(h - 1, y2 + expand_px)
        if blk.get("in_bubble"):
            rad = max(4, min(18, int(min(ex2 - ex1, ey2 - ey1) * 0.22)))
            draw.rounded_rectangle((ex1, ey1, ex2, ey2), radius=rad, fill=255)
        else:
            draw.rectangle((ex1, ey1, ex2, ey2), fill=255)
    return mask


def erase_text_regions(
    im_rgb: Image.Image,
    blocks: list[dict[str, Any]],
    *,
    inpaint_fn: Callable[[Image.Image, Image.Image], Image.Image] | None = None,
) -> Image.Image:
    """Erase original text using full-page LaMa if provided, else bubble-fill fallback."""
    active = [b for b in blocks if str(b.get("trans", "")).strip()]
    if not active:
        return im_rgb.copy()

    if inpaint_fn is not None:
        mask = build_text_mask(im_rgb.size, active, expand_px=4)
        return inpaint_fn(im_rgb, mask)

    canvas = im_rgb.convert("RGBA")
    overlay = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    w, h = canvas.size
    for blk in active:
        x1, y1, x2, y2 = _pct_to_px_box(blk, w, h)
        bw, bh = x2 - x1, y2 - y1
        if blk.get("in_bubble"):
            bg = _parse_hex(blk.get("bg"), (255, 255, 255))
            pad = max(2, min(6, int(min(bw, bh) * 0.04)))
            rad = max(4, min(20, int(min(bw, bh) * 0.25)))
            draw.rounded_rectangle(
                (max(0, x1 - pad), max(0, y1 - pad), min(w - 1, x2 + pad), min(h - 1, y2 + pad)),
                radius=rad,
                fill=(*bg, 248),
            )
        else:
            fg = _parse_hex(blk.get("fg"), (17, 17, 17))
            pill_rgb = (255, 255, 255) if _is_dark_rgb(fg) else (18, 18, 18)
            pad = 3
            draw.rounded_rectangle(
                (max(0, x1 - pad), max(0, y1 - pad), min(w - 1, x2 + pad), min(h - 1, y2 + pad)),
                radius=6,
                fill=(*pill_rgb, 212),
            )
    return Image.alpha_composite(canvas, overlay).convert("RGB")


def _wrap_horizontal_lines(
    draw: ImageDraw.ImageDraw, text: str, font: Any, max_w: float
) -> list[str]:
    paragraphs = [p.strip() for p in text.splitlines() if p.strip()]
    if not paragraphs:
        return []
    lines: list[str] = []
    for para in paragraphs:
        if _CJK_RE.search(para):
            cur = ""
            for ch in para:
                cand = cur + ch
                if cur and draw.textlength(cand, font=font) > max_w:
                    lines.append(cur)
                    cur = ch
                else:
                    cur = cand
            if cur:
                lines.append(cur)
        else:
            words = para.split(" ")
            cur = ""
            for wd in words:
                cand = f"{cur} {wd}".strip() if cur else wd
                if cur and draw.textlength(cand, font=font) > max_w:
                    lines.append(cur)
                    cur = wd
                else:
                    cur = cand
            if cur:
                lines.append(cur)
    return lines


def _layout_horizontal(
    draw: ImageDraw.ImageDraw,
    text: str,
    bw: int,
    bh: int,
    font_path: str | None,
) -> tuple[Any, list[str], float, float]:
    target_w = max(12.0, bw * 0.90)
    target_h = max(12.0, bh * 0.90)
    hi = min(40, max(13, int(bh * 0.48)))
    lo = 11
    best: tuple[Any, list[str], float, float] | None = None

    while lo <= hi:
        mid = (lo + hi) // 2
        font = _load_font(mid, font_path)
        lines = _wrap_horizontal_lines(draw, text, font, target_w)
        line_h = mid * 1.22
        total_h = len(lines) * line_h
        max_lw = max((draw.textlength(ln, font=font) for ln in lines), default=0.0)
        if max_lw <= target_w + 1.0 and total_h <= target_h + 1.0:
            best = (font, lines, line_h, total_h)
            lo = mid + 1
        else:
            hi = mid - 1

    if best is not None:
        return best
    font = _load_font(11, font_path)
    lines = _wrap_horizontal_lines(draw, text, font, target_w)
    line_h = 11 * 1.22
    return font, lines, line_h, len(lines) * line_h


def _wrap_vertical_columns(text: str, max_chars_per_col: int) -> list[str]:
    vert = text.translate(_VERT_PUNCT_MAP).replace("\r", "")
    per_col = max(1, max_chars_per_col)
    cols: list[str] = []
    for para in vert.split("\n"):
        cleaned = para.strip()
        if not cleaned:
            continue
        for i in range(0, len(cleaned), per_col):
            cols.append(cleaned[i : i + per_col])
    return cols


def _layout_vertical(
    text: str,
    bw: int,
    bh: int,
    font_path: str | None,
) -> tuple[Any, list[str], int, float, float]:
    target_w = max(12.0, bw * 0.90)
    target_h = max(12.0, bh * 0.90)
    hi = min(42, max(14, int(min(bw, bh) * 0.42)))
    lo = 11
    best: tuple[Any, list[str], int, float, float] | None = None

    while lo <= hi:
        mid = (lo + hi) // 2
        char_step = mid * 1.08
        col_pitch = mid * 1.18
        max_rows = max(1, int(target_h // char_step))
        cols = _wrap_vertical_columns(text, max_rows)
        total_w = len(cols) * col_pitch
        if total_w <= target_w + 1.0:
            font = _load_font(mid, font_path)
            best = (font, cols, mid, char_step, col_pitch)
            lo = mid + 1
        else:
            hi = mid - 1

    if best is not None:
        return best
    fs = 11
    char_step = fs * 1.08
    col_pitch = fs * 1.18
    max_rows = max(1, int(target_h // char_step))
    return _load_font(fs, font_path), _wrap_vertical_columns(text, max_rows), fs, char_step, col_pitch


def is_vertical_block(blk: dict[str, Any], bw: int, bh: int) -> bool:
    text = str(blk.get("trans", "")).strip()
    return bool(blk.get("vertical")) and (bh > bw * 1.15) and bool(_CJK_RE.search(text))


def typeset_blocks(
    im_rgb: Image.Image, blocks: list[dict[str, Any]], font_path: str | None = None
) -> Image.Image:
    """Render translated dialogue adaptively (vertical RTL or horizontal centered)."""
    canvas = im_rgb.copy()
    draw = ImageDraw.Draw(canvas)
    w, h = canvas.size
    resolved_font = font_path if font_path is not None else find_cjk_font()

    for blk in blocks:
        text = str(blk.get("trans", "")).strip()
        if not text:
            continue
        x1, y1, x2, y2 = _pct_to_px_box(blk, w, h)
        bw, bh = x2 - x1, y2 - y1
        in_bubble = bool(blk.get("in_bubble"))
        fg = _parse_hex(blk.get("fg"), (17, 17, 17))
        stroke_fill = (255, 255, 255) if _is_dark_rgb(fg) else (17, 17, 17)
        stroke_w = 0 if in_bubble else 2

        if is_vertical_block(blk, bw, bh):
            font, cols, _fs, char_step, col_pitch = _layout_vertical(
                text, bw, bh, resolved_font
            )
            if not cols:
                continue
            total_w = len(cols) * col_pitch
            right_x = x1 + (bw + total_w) * 0.5 - col_pitch * 0.5
            for ci, col_text in enumerate(cols):
                cx = right_x - ci * col_pitch
                col_h = len(col_text) * char_step
                cy = y1 + (bh - col_h) * 0.5 + char_step * 0.5
                for ri, ch in enumerate(col_text):
                    draw.text(
                        (cx, cy + ri * char_step),
                        ch,
                        font=font,
                        fill=fg,
                        anchor="mm",
                        stroke_width=stroke_w,
                        stroke_fill=stroke_fill,
                    )
        else:
            font, lines, line_h, total_h = _layout_horizontal(
                draw, text, bw, bh, resolved_font
            )
            if not lines:
                continue
            cx = x1 + bw * 0.5
            start_y = y1 + (bh - total_h) * 0.5 + line_h * 0.5
            for li, line in enumerate(lines):
                draw.text(
                    (cx, start_y + li * line_h),
                    line,
                    font=font,
                    fill=fg,
                    anchor="mm",
                    stroke_width=stroke_w,
                    stroke_fill=stroke_fill,
                )
    return canvas


def render_translated_page(
    image_bytes: bytes,
    blocks: list[dict[str, Any]],
    *,
    inpaint_fn: Callable[[Image.Image, Image.Image], Image.Image] | None = None,
    font_path: str | None = None,
    quality: int = 88,
) -> bytes:
    """Erase original text (full-page LaMa or bubble-fill) and typeset translated WebP."""
    with Image.open(io.BytesIO(image_bytes)) as raw_im:
        im_rgb = ImageOps.exif_transpose(raw_im).convert("RGB")
        erased = erase_text_regions(im_rgb, blocks, inpaint_fn=inpaint_fn)
        rendered = typeset_blocks(erased, blocks, font_path=font_path)
        buf = io.BytesIO()
        if _HAS_WEBP:
            rendered.save(buf, "WEBP", quality=quality, method=4)
        else:
            rendered.save(buf, "JPEG", quality=quality)
        return buf.getvalue()
