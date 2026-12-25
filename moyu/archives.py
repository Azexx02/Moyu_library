"""Unified comic archive reader supporting ZIP/CBZ natively and RAR/CBR/7Z/CB7 via CLI."""

from __future__ import annotations

import io
import shutil
import subprocess
import zipfile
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
