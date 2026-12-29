"""Regenerate SHA256SUMS for all tracked distribution files."""

from __future__ import annotations

import hashlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXCLUDE_DIRS = {".git", "__pycache__", ".venv", "venv", ".pytest_cache", ".ruff_cache", "build", "dist", ".gradle"}
EXCLUDE_ROOT_DIRS = {"state", "data", "library"}
EXCLUDE_FILES = {"SHA256SUMS", ".env", ".DS_Store", "Thumbs.db", "local.properties"}


def should_include(path: Path) -> bool:
    rel = path.relative_to(ROOT)
    if rel.parts and rel.parts[0] in EXCLUDE_ROOT_DIRS:
        return False
    if any(part in EXCLUDE_DIRS for part in rel.parts):
        return False
    if path.name in EXCLUDE_FILES or path.suffix in (".pyc", ".pyo", ".sqlite3", ".pem", ".apk", ".dex"):
        return False
    return path.is_file()


def main() -> None:
    files = sorted(
        (p for p in ROOT.rglob("*") if should_include(p)),
        key=lambda p: p.relative_to(ROOT).as_posix(),
    )
    lines = []
    for path in files:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        lines.append(f"{digest}  {path.relative_to(ROOT).as_posix()}")
    (ROOT / "SHA256SUMS").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    print(f"Wrote {len(lines)} checksums to SHA256SUMS")


if __name__ == "__main__":
    main()
