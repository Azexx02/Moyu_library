"""Prefetch and SHA-256-verify built-in starter ONNX models for Docker image builds."""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from moyu.onnx_ocr import (  # noqa: E402
    BUILTIN_MODEL_GROUPS,
    DEFAULT_HF_ENDPOINT,
    MODEL_SPECS,
    ModelFileSpec,
    normalize_hf_endpoint,
)


def _download_one(spec: ModelFileSpec, target_dir: Path, endpoint: str) -> None:
    dest = target_dir / spec.rel_path
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_file() and dest.stat().st_size == spec.size:
        if not spec.sha256 or hashlib.sha256(dest.read_bytes()).hexdigest().lower() == spec.sha256.lower():
            print(f"[skip] {spec.rel_path} already verified")
            return

    url = f"{endpoint}/{spec.repo_id}/resolve/main/{spec.filename}"
    tmp = dest.with_suffix(dest.suffix + ".part")
    last_err: Exception | None = None
    for attempt in range(1, 4):
        try:
            print(f"[fetch {attempt}/3] {url}")
            req = urllib.request.Request(url, headers={"User-Agent": "MoyuWeb-ModelPrefetch/1.0"})
            hasher = hashlib.sha256()
            total = 0
            with urllib.request.urlopen(req, timeout=180) as resp, tmp.open("wb") as fh:
                while True:
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    fh.write(chunk)
                    hasher.update(chunk)
                    total += len(chunk)
            if total <= 0:
                raise RuntimeError(f"Empty response for {spec.filename}")
            if spec.sha256 and hasher.hexdigest().lower() != spec.sha256.lower():
                raise RuntimeError(
                    f"SHA-256 mismatch for {spec.filename}: got {hasher.hexdigest()}, expected {spec.sha256}"
                )
            os.replace(tmp, dest)
            print(f"[ok] {spec.rel_path} ({total} bytes)")
            return
        except Exception as exc:
            last_err = exc
            tmp.unlink(missing_ok=True)
            if attempt < 3:
                time.sleep(2.0 * attempt)
    raise RuntimeError(f"Failed to download {spec.rel_path}: {last_err}")


BUILTIN_FONT_NAME = "LXGWMarkerGothic-Regular.ttf"
BUILTIN_FONT_URL = (
    "https://raw.githubusercontent.com/lxgw/LxgwMarkerGothic/main/fonts/ttf/"
    "LXGWMarkerGothic-Regular.ttf"
)
_FONT_MAGICS = (b"\x00\x01\x00\x00", b"OTTO", b"ttcf", b"true")


def _download_font(fonts_dir: Path) -> None:
    dest = fonts_dir / BUILTIN_FONT_NAME
    fonts_dir.mkdir(parents=True, exist_ok=True)
    if dest.is_file() and dest.stat().st_size > 1_000_000:
        header = dest.read_bytes()[:4]
        if header in _FONT_MAGICS:
            print(f"[skip] {BUILTIN_FONT_NAME} already present")
            return
    tmp = dest.with_suffix(".ttf.part")
    last_err: Exception | None = None
    for attempt in range(1, 4):
        try:
            print(f"[font {attempt}/3] {BUILTIN_FONT_URL}")
            req = urllib.request.Request(
                BUILTIN_FONT_URL, headers={"User-Agent": "MoyuWeb-ModelPrefetch/1.0"}
            )
            with urllib.request.urlopen(req, timeout=120) as resp, tmp.open("wb") as fh:
                data = resp.read()
                fh.write(data)
            if len(data) <= 1_000_000 or data[:4] not in _FONT_MAGICS:
                raise RuntimeError(f"Invalid font payload for {BUILTIN_FONT_NAME}")
            os.replace(tmp, dest)
            print(f"[ok] {BUILTIN_FONT_NAME} ({len(data)} bytes)")
            return
        except Exception as exc:
            last_err = exc
            tmp.unlink(missing_ok=True)
            if attempt < 3:
                time.sleep(2.0 * attempt)
    raise RuntimeError(f"Failed to download {BUILTIN_FONT_NAME}: {last_err}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Prefetch built-in ONNX OCR models.")
    parser.add_argument("target_dir", nargs="?", default="/app/models/onnx")
    parser.add_argument(
        "--hf-endpoint",
        default=os.environ.get("MOYU_HF_ENDPOINT", DEFAULT_HF_ENDPOINT),
    )
    parser.add_argument(
        "--groups",
        default=",".join(BUILTIN_MODEL_GROUPS),
        help="Comma-separated model groups to prefetch.",
    )
    parser.add_argument(
        "--fonts-dir",
        default="",
        help="Optional directory to prefetch built-in LXGW Marker Gothic manga font.",
    )
    args = parser.parse_args()

    endpoint = normalize_hf_endpoint(args.hf_endpoint)
    target = Path(args.target_dir)
    groups = {g.strip() for g in args.groups.split(",") if g.strip()}
    specs = [s for s in MODEL_SPECS if s.group in groups]
    if not specs:
        raise SystemExit(f"No model specs matched groups: {sorted(groups)}")

    for spec in specs:
        _download_one(spec, target, endpoint)
    print(f"Prefetched {len(specs)} files into {target}")

    if args.fonts_dir:
        _download_font(Path(args.fonts_dir))


if __name__ == "__main__":
    main()
