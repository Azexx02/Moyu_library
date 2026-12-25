"""Unified comic archive reader supporting ZIP/CBZ natively and RAR/CBR/7Z/CB7 via CLI."""

from __future__ import annotations

import atexit
import io
import os
import shutil
import subprocess
import tempfile
import threading
import zipfile
from collections import OrderedDict
from pathlib import Path

ZIP_EXTS = (".zip", ".cbz")
EXT_ARCHIVE_EXTS = (".rar", ".cbr", ".7z", ".cb7")
ALL_ARCHIVE_EXTS = ZIP_EXTS + EXT_ARCHIVE_EXTS


def find_archive_tool() -> tuple[str, str] | None:
    """Locate an installed archive CLI tool for RAR/7Z extraction."""
    for exe in ("7zz", "7z"):
        found = shutil.which(exe)
        if found:
            return ("7z", found)
    bsdtar = shutil.which("bsdtar")
    if bsdtar:
        return ("bsdtar", bsdtar)
    return None


def _safe_member_name(member: str) -> str:
    cleaned = member.replace("\\", "/")
    if (
        not cleaned
        or cleaned.startswith(("/", "-"))
        or (len(cleaned) >= 2 and cleaned[1] == ":")
        or any(ord(ch) < 32 for ch in cleaned)
        or any(part in ("..", "") for part in cleaned.split("/") if part)
    ):
        raise ValueError("压缩包成员路径无效。")
    if ".." in cleaned.split("/"):
        raise ValueError("压缩包成员路径包含非法跳转。")
    return cleaned


class ExtractedArchiveCache:
    """Thread-safe single-flight temp extraction cache for solid RAR/CBR/7Z/CB7 archives."""

    def __init__(self, max_entries: int = 2) -> None:
        self._max_entries = max(1, max_entries)
        self._lock = threading.Lock()
        self._entries: OrderedDict[tuple[str, int, int], Path] = OrderedDict()
        self._key_locks: dict[tuple[str, int, int], threading.Lock] = {}
        self._refs: dict[Path, int] = {}
        self._pending_rm: set[Path] = set()

    def _get_key_lock(self, key: tuple[str, int, int]) -> threading.Lock:
        with self._lock:
            lk = self._key_locks.get(key)
            if lk is None:
                lk = threading.Lock()
                self._key_locks[key] = lk
            return lk

    def _release_dir(self, dest: Path) -> None:
        with self._lock:
            left = max(0, self._refs.get(dest, 1) - 1)
            if left == 0:
                self._refs.pop(dest, None)
                if dest in self._pending_rm:
                    self._pending_rm.discard(dest)
                    should_rm = True
                else:
                    should_rm = False
            else:
                self._refs[dest] = left
                should_rm = False
        if should_rm:
            shutil.rmtree(dest, ignore_errors=True)

    def _extract_to_temp(self, resolved: Path, max_archive_bytes: int) -> Path:
        tool = find_archive_tool()
        if tool is None:
            raise ValueError(
                "未检测到 RAR/7Z 解压工具（Docker 镜像已内置；裸机部署请安装 7zip 或 libarchive-tools）。"
            )
        kind, exe = tool
        dest = Path(tempfile.mkdtemp(prefix="moyu-xarc-"))
        try:
            if kind == "7z":
                cmd = [exe, "x", "-y", f"-o{dest}", "--", str(resolved)]
            else:
                cmd = [exe, "-xf", str(resolved), "-C", str(dest)]
            subprocess.run(cmd, capture_output=True, timeout=60, check=True)
            total_size = 0
            limit_bytes = max_archive_bytes * 2
            dest_resolved = dest.resolve()
            for root_str, dirnames, filenames in os.walk(dest_resolved, followlinks=False):
                root_p = Path(root_str)
                for dn in list(dirnames):
                    dp = root_p / dn
                    if dp.is_symlink():
                        dp.unlink(missing_ok=True)
                        dirnames.remove(dn)
                for fn in filenames:
                    fp = root_p / fn
                    if fp.is_symlink():
                        fp.unlink(missing_ok=True)
                        continue
                    try:
                        total_size += fp.stat().st_size
                    except OSError:
                        continue
                    if total_size > limit_bytes:
                        raise ValueError("压缩包解压后超出容量上限。")
            return dest_resolved
        except Exception:
            shutil.rmtree(dest, ignore_errors=True)
            raise

    def read_member(
        self,
        disk_path: Path,
        member: str,
        max_bytes: int,
        max_archive_bytes: int = 256 * 1024 * 1024,
    ) -> bytes:
        safe = _safe_member_name(member)
        resolved = disk_path.resolve()
        st = resolved.stat()
        key = (str(resolved), st.st_mtime_ns, st.st_size)

        dest: Path | None = None
        with self._lock:
            existing = self._entries.get(key)
            if existing is not None and existing.is_dir():
                self._entries.move_to_end(key)
                self._refs[existing] = self._refs.get(existing, 0) + 1
                dest = existing

        if dest is None:
            key_lock = self._get_key_lock(key)
            to_rm: list[Path] = []
            with key_lock:
                with self._lock:
                    existing = self._entries.get(key)
                    if existing is not None and existing.is_dir():
                        self._entries.move_to_end(key)
                        self._refs[existing] = self._refs.get(existing, 0) + 1
                        dest = existing
                if dest is None:
                    extracted = self._extract_to_temp(resolved, max_archive_bytes)
                    with self._lock:
                        self._entries[key] = extracted
                        self._entries.move_to_end(key)
                        self._refs[extracted] = self._refs.get(extracted, 0) + 1
                        dest = extracted
                        while len(self._entries) > self._max_entries:
                            _, old_dir = self._entries.popitem(last=False)
                            if self._refs.get(old_dir, 0) > 0:
                                self._pending_rm.add(old_dir)
                            else:
                                to_rm.append(old_dir)
            for old_dir in to_rm:
                shutil.rmtree(old_dir, ignore_errors=True)

        assert dest is not None
        try:
            dest_resolved = dest.resolve()
            candidate = dest_resolved.joinpath(*safe.split("/"))
            if candidate.is_symlink():
                raise ValueError("压缩包成员不允许为符号链接。")
            target = candidate.resolve()
            if not target.is_relative_to(dest_resolved) or not target.is_file():
                raise FileNotFoundError("压缩包内未找到指定图片。")
            if target.stat().st_size > max_bytes:
                raise ValueError("压缩包内文件超过大小上限。")
            return target.read_bytes()
        finally:
            self._release_dir(dest)

    def clear(self) -> None:
        to_rm: list[Path] = []
        with self._lock:
            for d in self._entries.values():
                if self._refs.get(d, 0) > 0:
                    self._pending_rm.add(d)
                else:
                    to_rm.append(d)
            self._entries.clear()
            self._key_locks.clear()
            for d in list(self._pending_rm):
                if self._refs.get(d, 0) == 0:
                    self._pending_rm.discard(d)
                    to_rm.append(d)
        for d in to_rm:
            shutil.rmtree(d, ignore_errors=True)


_EXTRACTED_CACHE = ExtractedArchiveCache(max_entries=2)
atexit.register(_EXTRACTED_CACHE.clear)


class ArchiveHandle:
    """Context-managed wrapper providing uniform list/read over ZIP, RAR, and 7Z."""

    def __init__(
        self,
        *,
        zip_obj: zipfile.ZipFile | None = None,
        disk_path: Path | None = None,
        owns_zip: bool = True,
    ) -> None:
        self._zip = zip_obj
        self._disk_path = disk_path
        self._owns_zip = owns_zip
        self._tool: tuple[str, str] | None = None

    def _require_tool(self) -> tuple[str, str]:
        if self._tool is None:
            tool = find_archive_tool()
            if tool is None:
                raise ValueError(
                    "未检测到 RAR/7Z 解压工具（Docker 镜像已内置；裸机部署请安装 7zip 或 libarchive-tools）。"
                )
            self._tool = tool
        return self._tool

    def list_files(self) -> list[str]:
        if self._zip is not None:
            return [
                info.filename.replace("\\", "/")
                for info in self._zip.infolist()
                if not info.is_dir()
            ]
        assert self._disk_path is not None
        kind, exe = self._require_tool()
        resolved_path = str(self._disk_path.resolve())
        if kind == "7z":
            proc = subprocess.run(
                [exe, "l", "-slt", "-ba", "--", resolved_path],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                check=True,
            )
            files: list[str] = []
            cur_path = ""
            is_dir = False
            for line in proc.stdout.splitlines():
                if line.startswith("Path = "):
                    if cur_path and not is_dir:
                        files.append(cur_path.replace("\\", "/"))
                    cur_path = line[7:].strip()
                    is_dir = False
                elif line.startswith("Folder = +") or line.startswith("Attributes = D"):
                    is_dir = True
            if cur_path and not is_dir:
                files.append(cur_path.replace("\\", "/"))
            return files

        proc = subprocess.run(
            [exe, "-tf", resolved_path],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=True,
        )
        return [
            line.strip().replace("\\", "/")
            for line in proc.stdout.splitlines()
            if line.strip() and not line.strip().endswith("/")
        ]

    def read_member(self, member: str, max_bytes: int) -> bytes:
        if self._zip is not None:
            info = self._zip.getinfo(member)
            if info.file_size > max_bytes:
                raise ValueError("压缩包内文件超过大小上限。")
            with self._zip.open(info, "r") as fh:
                data = fh.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise ValueError("压缩包内文件超过大小上限。")
            return data

        assert self._disk_path is not None
        safe = _safe_member_name(member)
        kind, exe = self._require_tool()
        resolved_path = str(self._disk_path.resolve())
        cmd = (
            [exe, "x", "-so", "--", resolved_path, safe]
            if kind == "7z"
            else [exe, "-xOf", resolved_path, "--", safe]
        )
        proc = subprocess.run(cmd, capture_output=True, timeout=30, check=True)
        if len(proc.stdout) > max_bytes:
            raise ValueError("压缩包内文件超过大小上限。")
        return proc.stdout

    def read_member_fast(
        self,
        member: str,
        max_bytes: int,
        max_archive_bytes: int = 256 * 1024 * 1024,
    ) -> bytes:
        if self._zip is not None:
            return self.read_member(member, max_bytes)
        assert self._disk_path is not None
        try:
            return _EXTRACTED_CACHE.read_member(
                self._disk_path, member, max_bytes, max_archive_bytes
            )
        except ValueError:
            return self.read_member(member, max_bytes)

    def close(self) -> None:
        if self._zip is not None and self._owns_zip:
            self._zip.close()
        self._zip = None


def open_bytes_zip(data: bytes) -> ArchiveHandle:
    return ArchiveHandle(zip_obj=zipfile.ZipFile(io.BytesIO(data), "r"))


def open_path_archive(path: Path) -> ArchiveHandle:
    if path.suffix.lower() in ZIP_EXTS:
        return ArchiveHandle(zip_obj=zipfile.ZipFile(path, "r"))
    return ArchiveHandle(disk_path=path)
