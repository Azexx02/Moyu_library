"""Unified storage backends for SMB shares, local directories, and WebDAV."""

from __future__ import annotations

import base64
import contextlib
import email.utils
import http.client
import io
import ipaddress
import ntpath
import os
import posixpath
import re
import secrets
import socket
import ssl
import tempfile
import threading
import time
import urllib.parse
import zipfile
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from lxml import etree as ET

from moyu.archives import ArchiveHandle, ZIP_EXTS, open_bytes_zip, open_path_archive
from moyu.config import Config, _parse_local_roots, is_ip_allowed

try:
    import smbclient
except ImportError:  # pragma: no cover - allows unit tests without smbprotocol
    smbclient = None  # type: ignore[assignment]

_INVALID_SEGMENT_RE = re.compile(r'[:*?"<>|\x00-\x1f]')
_DAV_NS = {"d": "DAV:"}
_ARCHIVE_CACHE_SIZE = 4
_LOCAL_ZIP_POOL_SIZE = 6


def _validate_child_segment(child: str) -> str:
    if (
        not child
        or child in (".", "..")
        or "/" in child
        or "\\" in child
        or any(ord(ch) < 32 for ch in child)
    ):
        raise ValueError("无效的文件名。")
    return child


def _check_header_safe(val: str) -> None:
    if any(ch in val for ch in ("\r", "\n", "\x00")):
        raise ValueError("请求头包含非法控制字符。")


@dataclass(frozen=True)
class DirEntry:
    """Normalized directory listing entry across storage protocols."""

    name: str
    is_dir: bool
    is_file: bool
    mtime_ns: int = 0
    size: int = 0


def require_smbclient() -> Any:
    """Return the smbclient module or raise a helpful error if missing."""
    if smbclient is None:
        raise RuntimeError(
            "smbprotocol is not installed; install dependencies from requirements.txt"
        )
    return smbclient


def configure_smb() -> None:
    """Apply global SMB client settings at server startup."""
    if smbclient is None:
        return
    smbclient.ClientConfig(skip_dfs=True)


def _check_not_unwanted_ip(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address, config: Config
) -> None:
    if not is_ip_allowed(ip, config.allowed_nas_nets):
        raise ValueError("目标地址不在允许的网段内。")

    if ip.is_loopback or ip.is_link_local:
        explicit_match = any(
            ip.version == net.version
            and ip in net
            and net.prefixlen >= 8
            and (net.is_loopback if ip.is_loopback else net.is_link_local)
            for net in config.allowed_nas_nets
        )
        if not explicit_match:
            raise ValueError("不允许连接回环或链路本地地址。")

    for net in config.allowed_nas_nets:
        if ip.version == net.version and ip in net:
            if net.prefixlen < 31 and ip in (net.network_address, net.broadcast_address):
                raise ValueError("目标地址不能是网络地址或广播地址。")

    if config.host not in ("0.0.0.0", "::", ""):
        try:
            host_ip = ipaddress.ip_address(config.host)
        except ValueError:
            host_ip = None
        if host_ip is not None and ip == host_ip:
            raise ValueError("目标地址不能与服务器自身地址相同。")


def validate_smb_path(path: str, config: Config) -> str:
    """Validate and normalize an SMB path against configured allowed NAS networks."""
    cleaned = re.sub(r"^smb://", "", path.strip(), flags=re.I).replace("/", "\\").strip("\\")
    parts = cleaned.split("\\")
    if len(parts) < 2 or any(
        not part or part in (".", "..") or _INVALID_SEGMENT_RE.search(part)
        for part in parts
    ):
        raise ValueError("无效的 SMB 共享路径。")

    ip = ipaddress.IPv4Address(parts[0])
    _check_not_unwanted_ip(ip, config)
    return "\\\\" + cleaned


_SAFE_USER_RE = re.compile(r"^[\w.-]{1,40}$")


def resolve_user_local_roots(
    user_row: Any, config: Config
) -> tuple[tuple[Path, ...], tuple[tuple[str, Path], ...]]:
    """Return effective ``(roots, labeled_roots)`` for *user_row* capped by ``config.local_roots``."""
    global_roots = tuple(r.resolve() for r in config.local_roots)
    global_labels = config.local_root_labels or tuple(
        (str(p), p) for p in config.local_roots
    )
    if not global_roots:
        return (), ()

    if user_row["admin"]:
        return config.local_roots, global_labels

    row_keys = user_row.keys() if hasattr(user_row, "keys") else ()
    raw_override = (
        str(user_row["local_roots"] or "").strip() if "local_roots" in row_keys else ""
    )
    spec = raw_override if raw_override else config.default_user_local_roots.strip()

    if spec.lower() in ("", "none", "off", "false"):
        return (), ()
    if spec.lower() in ("*", "all"):
        return config.local_roots, global_labels

    if "{user}" in spec:
        username = str(user_row["name"] or "").strip()
        if not _SAFE_USER_RE.match(username) or username in (".", ".."):
            return (), ()
        spec = spec.replace("{user}", username)

    _parsed_roots, parsed_labels = _parse_local_roots(spec)
    allowed_paths: list[Path] = []
    allowed_labels: list[tuple[str, Path]] = []
    for label, path_obj in parsed_labels:
        candidate = path_obj
        if not candidate.is_absolute() and len(global_roots) == 1:
            candidate = global_roots[0] / candidate
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if any(resolved == root or resolved.is_relative_to(root) for root in global_roots):
            allowed_paths.append(candidate)
            allowed_labels.append((label, candidate))
    return tuple(allowed_paths), tuple(allowed_labels)


def validate_local_path(
    raw_path: str,
    config: Config,
    allowed_roots: tuple[Path, ...] | None = None,
) -> Path:
    """Validate a local directory path against *allowed_roots* (defaults to ``MOYU_LOCAL_ROOTS``)."""
    effective = config.local_roots if allowed_roots is None else allowed_roots
    if not effective:
        raise ValueError("当前账号没有可用的本地目录权限。")

    cleaned = raw_path.strip()
    if cleaned.lower().startswith("local://"):
        cleaned = cleaned[8:]
    if not cleaned or "\x00" in cleaned:
        raise ValueError("无效的本地目录路径。")

    candidate = Path(cleaned)
    roots = [root.resolve() for root in effective]
    if not candidate.is_absolute():
        if len(roots) == 1:
            candidate = roots[0] / candidate
        else:
            raise ValueError("配置了多个本地根目录，请填写完整绝对路径。")

    resolved = candidate.resolve()
    if not any(resolved == root or resolved.is_relative_to(root) for root in roots):
        raise ValueError("目录不在允许的本地根目录范围内。")
    if not resolved.exists() or not resolved.is_dir():
        raise ValueError("本地目录不存在或无法访问。")
    return resolved


def list_local_subdirs(
    raw_path: str,
    config: Config,
    allowed_roots: tuple[Path, ...],
) -> dict[str, Any]:
    """List visible subdirectories under *raw_path* strictly inside *allowed_roots*."""
    current = validate_local_path(raw_path, config, allowed_roots=allowed_roots)
    roots = [root.resolve() for root in allowed_roots]
    parent_candidate = current.parent
    parent_str = (
        str(parent_candidate)
        if parent_candidate != current
        and any(parent_candidate == r or parent_candidate.is_relative_to(r) for r in roots)
        else None
    )
    dirs: list[dict[str, str]] = []
    with os.scandir(current) as it:
        for entry in it:
            if entry.name.startswith(".") or not entry.is_dir(follow_symlinks=False):
                continue
            try:
                resolved = Path(entry.path).resolve()
            except OSError:
                continue
            if not any(resolved == r or resolved.is_relative_to(r) for r in roots):
                continue
            dirs.append({"name": entry.name, "path": str(resolved)})
    dirs.sort(key=lambda item: item["name"].lower())
    return {"current": str(current), "parent": parent_str, "dirs": dirs}


def create_local_subdir(
    parent_raw: str,
    name: str,
    config: Config,
    allowed_roots: tuple[Path, ...],
) -> Path:
    """Create a new subdirectory inside *parent_raw* strictly within *allowed_roots*."""
    parent = validate_local_path(parent_raw, config, allowed_roots=allowed_roots)
    cleaned = name.strip()
    if (
        not cleaned
        or len(cleaned) > 80
        or cleaned.startswith(".")
        or cleaned in (".", "..")
        or "/" in cleaned
        or "\\" in cleaned
        or _INVALID_SEGMENT_RE.search(cleaned)
    ):
        raise ValueError("目录名称无效（不能包含路径分隔符或特殊字符，且不能以 . 开头）。")
    target = (parent / cleaned).resolve()
    roots = [root.resolve() for root in allowed_roots]
    if target.parent != parent or not any(target.is_relative_to(r) for r in roots):
        raise ValueError("禁止在允许的根目录之外创建目录。")
    target.mkdir(exist_ok=False)
    return target


def validate_webdav_url(raw_url: str, config: Config) -> str:
    """Validate and normalize a WebDAV URL with SSRF protection."""
    cleaned = raw_url.strip()
    if cleaned.lower().startswith("dav://"):
        cleaned = "http://" + cleaned[6:]
    elif cleaned.lower().startswith("davs://"):
        cleaned = "https://" + cleaned[7:]

    parsed = urllib.parse.urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("无效的 WebDAV 地址（需以 http:// 或 https:// 开头）。")
    if parsed.query or parsed.fragment:
        raise ValueError("WebDAV 目录地址不能包含查询参数或片段。")

    hostname = parsed.hostname
    if not config.allow_public_webdav:
        try:
            direct_ip = ipaddress.ip_address(hostname)
            if isinstance(direct_ip, ipaddress.IPv6Address) and direct_ip.ipv4_mapped:
                direct_ip = direct_ip.ipv4_mapped
            _check_not_unwanted_ip(direct_ip, config)
        except ValueError as exc:
            # Re-raise if it was our validation error rather than non-IP hostname
            if "目标地址" in str(exc) or "回环" in str(exc):
                raise
            try:
                infos = socket.getaddrinfo(hostname, parsed.port or (443 if scheme == "https" else 80))
            except socket.gaierror as gexc:
                raise ValueError("无法解析 WebDAV 主机名。") from gexc
            if not infos:
                raise ValueError("无法解析 WebDAV 主机名。")
            for info in infos:
                addr = ipaddress.ip_address(info[4][0])
                if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
                    addr = addr.ipv4_mapped
                _check_not_unwanted_ip(addr, config)

    # Normalize path keeping UTF-8 characters unescaped in display form
    unquoted_path = urllib.parse.unquote(parsed.path or "/")
    parts = [p for p in unquoted_path.split("/") if p]
    if any(p in (".", "..") or "\\" in p or "\x00" in p for p in parts):
        raise ValueError("无效的 WebDAV 路径。")
    norm_path = "/" + "/".join(parts)
    if parts:
        norm_path += "/"

    port_str = f":{parsed.port}" if parsed.port else ""
    host_str = f"[{hostname}]" if ":" in hostname else hostname
    return f"{scheme}://{host_str}{port_str}{norm_path}"


def detect_protocol(path: str, explicit: str | None = None) -> str:
    """Determine storage protocol from explicit override or path prefix."""
    if explicit:
        proto = explicit.strip().lower()
        if proto in ("smb", "local", "webdav"):
            return proto
        raise ValueError("不支持的存储协议。")
    raw = path.strip().lower()
    if raw.startswith(("http://", "https://", "dav://", "davs://")):
        return "webdav"
    if raw.startswith("local://") or raw.startswith("/"):
        return "local"
    return "smb"


def _backup_suffix() -> str:
    return time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(4)


def backup_name_pattern(filename: str) -> re.Pattern[str]:
    """Return strict regex matching Moyu backup files for *filename*."""
    return re.compile(rf"^{re.escape('.' + filename + '.')}(\d{{8}}-\d{{6}})-[0-9a-f]{{8}}\.bak$")


class StorageBackend:
    """Abstract interface implemented by SMB, Local, and WebDAV backends."""

    protocol: str
    root_path: str

    @property
    def display_name(self) -> str:
        name = self.basename(self.root_path.rstrip("\\/"))
        return name or self.root_path

    def join(self, parent: str, child: str) -> str:
        raise NotImplementedError

    def dirname(self, path: str) -> str:
        raise NotImplementedError

    def basename(self, path: str) -> str:
        raise NotImplementedError

    def relative_path(self, path: str) -> str:
        raise NotImplementedError

    def list_dir(self, path: str) -> list[DirEntry]:
        raise NotImplementedError

    def read_bytes(self, path: str, max_bytes: int) -> bytes:
        raise NotImplementedError

    @contextlib.contextmanager
    def open_archive(self, path: str, max_bytes: int) -> Iterator[zipfile.ZipFile]:
        raise NotImplementedError

    @contextlib.contextmanager
    def open_archive_handle(self, path: str, max_bytes: int) -> Iterator[ArchiveHandle]:
        with self.open_archive(path, max_bytes) as zf:
            yield ArchiveHandle(zip_obj=zf)

    def commit_bytes(self, path: str, old: bytes, data: bytes, max_bytes: int) -> str:
        raise NotImplementedError

    def write_new_file(self, path: str, data: bytes, max_bytes: int) -> None:
        raise NotImplementedError

    def delete_file(self, path: str) -> None:
        raise NotImplementedError

    def list_backups(self, path: str) -> list[dict[str, str]]:
        """List hidden .bak backups generated for *path*, newest first."""
        pattern = backup_name_pattern(self.basename(path))
        results: list[dict[str, str]] = []
        for entry in self.list_dir(self.dirname(path)):
            if not entry.is_file:
                continue
            match = pattern.match(entry.name)
            if match:
                stamp = match.group(1)
                display_time = (
                    f"{stamp[0:4]}-{stamp[4:6]}-{stamp[6:8]} "
                    f"{stamp[9:11]}:{stamp[11:13]}:{stamp[13:15]}"
                )
                results.append({"name": entry.name, "time": display_time})
        results.sort(key=lambda item: item["name"], reverse=True)
        return results

    def close(self) -> None:
        pass


class SMBBackend(StorageBackend):
    """SMB2/3 share backend backed by smbprotocol/smbclient."""

    protocol = "smb"

    def __init__(self, path: str, user: str, password: str) -> None:
        self.root_path = path
        self.opts: dict[str, Any] = {
            "username": user,
            "password": password,
            "connection_cache": {},
            "connection_timeout": 8,
        }
        self._archive_cache: OrderedDict[str, bytes] = OrderedDict()
        self._spool_cache: OrderedDict[str, Path] = OrderedDict()
        self._cache_lock = threading.Lock()
        self._spool_refs: dict[Path, int] = {}
        self._pending_unlink: set[Path] = set()
        self._inflight_archive_locks: dict[str, threading.Lock] = {}

    def _get_archive_lock(self, path: str) -> threading.Lock:
        with self._cache_lock:
            lk = self._inflight_archive_locks.get(path)
            if lk is None:
                lk = threading.Lock()
                self._inflight_archive_locks[path] = lk
            return lk

    def join(self, parent: str, child: str) -> str:
        return ntpath.join(parent, _validate_child_segment(child))

    def dirname(self, path: str) -> str:
        return ntpath.dirname(path)

    def basename(self, path: str) -> str:
        return ntpath.basename(path)

    def relative_path(self, path: str) -> str:
        prefix = self.root_path.rstrip("\\") + "\\"
        if path.startswith(prefix):
            return path[len(prefix) :]
        return ntpath.basename(path)

    def list_dir(self, path: str) -> list[DirEntry]:
        client = require_smbclient()
        entries: list[DirEntry] = []
        for entry in client.scandir(path, **self.opts):
            is_dir = entry.is_dir(follow_symlinks=False)
            is_file = entry.is_file(follow_symlinks=False)
            mtime_ns = 0
            size = 0
            if is_file:
                try:
                    st = entry.stat(follow_symlinks=False)
                    mtime_ns = int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1_000_000_000)))
                    size = int(st.st_size)
                except Exception:
                    pass
            entries.append(
                DirEntry(
                    name=entry.name,
                    is_dir=is_dir,
                    is_file=is_file,
                    mtime_ns=mtime_ns,
                    size=size,
                )
            )
        return entries

    def read_bytes(self, path: str, max_bytes: int) -> bytes:
        client = require_smbclient()
        with client.open_file(path, mode="rb", **self.opts) as fh:
            data = fh.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError(f"文件超过 {max_bytes // (1024 * 1024)} MiB。")
        return data

    @contextlib.contextmanager
    def open_archive(self, path: str, max_bytes: int) -> Iterator[zipfile.ZipFile]:
        with self._cache_lock:
            data = self._archive_cache.get(path)
            if data is not None:
                self._archive_cache.move_to_end(path)
        if data is None:
            data = self.read_bytes(path, max_bytes)
            with self._cache_lock:
                self._archive_cache[path] = data
                self._archive_cache.move_to_end(path)
                if len(self._archive_cache) > _ARCHIVE_CACHE_SIZE:
                    self._archive_cache.popitem(last=False)
        with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
            yield zf

    def commit_bytes(self, path: str, old: bytes, data: bytes, max_bytes: int) -> str:
        client = require_smbclient()
        if len(data) > max_bytes:
            raise ValueError("编辑结果超出容量限制。")
        if data == old:
            raise ValueError("内容没有变化。")

        base = ntpath.dirname(path)
        suffix = _backup_suffix()
        backup = ntpath.join(base, f".{ntpath.basename(path)}.{suffix}.bak")
        temp = ntpath.join(base, f".moyu-{suffix}.tmp")
        created = False
        try:
            with client.open_file(temp, "xb", **self.opts) as out:
                created = True
                out.write(data)
            if self.read_bytes(temp, max_bytes) != data:
                raise ValueError("临时文件校验失败。")
            with client.open_file(backup, "xb", **self.opts) as out:
                out.write(old)
            if self.read_bytes(backup, max_bytes) != old:
                raise ValueError("备份校验失败。")
            if self.read_bytes(path, max_bytes) != old:
                raise ValueError("NAS 原件已经改变，请重新打开。")
            client.replace(temp, path, **self.opts)
            created = False
        finally:
            if created:
                try:
                    client.remove(temp, **self.opts)
                except Exception:
                    pass
        return ntpath.basename(backup)

    @contextlib.contextmanager
    def open_archive_handle(self, path: str, max_bytes: int) -> Iterator[ArchiveHandle]:
        if path.lower().endswith(ZIP_EXTS):
            with self._cache_lock:
                data = self._archive_cache.get(path)
                if data is not None:
                    self._archive_cache.move_to_end(path)
            if data is None:
                with self._get_archive_lock(path):
                    with self._cache_lock:
                        data = self._archive_cache.get(path)
                        if data is not None:
                            self._archive_cache.move_to_end(path)
                    if data is None:
                        data = self.read_bytes(path, max_bytes)
                        with self._cache_lock:
                            self._archive_cache[path] = data
                            self._archive_cache.move_to_end(path)
                            if len(self._archive_cache) > _ARCHIVE_CACHE_SIZE:
                                self._archive_cache.popitem(last=False)
            handle = open_bytes_zip(data)
            try:
                yield handle
            finally:
                handle.close()
            return

        with self._cache_lock:
            spooled = self._spool_cache.get(path)
            if spooled is not None and spooled.exists():
                self._spool_cache.move_to_end(path)
                self._spool_refs[spooled] = self._spool_refs.get(spooled, 0) + 1
            else:
                spooled = None
        if spooled is None:
            with self._get_archive_lock(path):
                with self._cache_lock:
                    spooled = self._spool_cache.get(path)
                    if spooled is not None and spooled.exists():
                        self._spool_cache.move_to_end(path)
                        self._spool_refs[spooled] = self._spool_refs.get(spooled, 0) + 1
                    else:
                        spooled = None
                if spooled is None:
                    data = self.read_bytes(path, max_bytes)
                    suffix = ntpath.splitext(path)[1].lower() or ".bin"
                    fd, tmp_name = tempfile.mkstemp(prefix="moyu-arc-", suffix=suffix)
                    os.close(fd)
                    spooled = Path(tmp_name)
                    spooled.write_bytes(data)
                    with self._cache_lock:
                        self._spool_cache[path] = spooled
                        self._spool_cache.move_to_end(path)
                        self._spool_refs[spooled] = self._spool_refs.get(spooled, 0) + 1
                        if len(self._spool_cache) > 2:
                            _, old_path = self._spool_cache.popitem(last=False)
                            if self._spool_refs.get(old_path, 0) > 0:
                                self._pending_unlink.add(old_path)
                            else:
                                old_path.unlink(missing_ok=True)
        handle = open_path_archive(spooled)
        try:
            yield handle
        finally:
            handle.close()
            with self._cache_lock:
                left = max(0, self._spool_refs.get(spooled, 1) - 1)
                if left == 0:
                    self._spool_refs.pop(spooled, None)
                    if spooled in self._pending_unlink:
                        self._pending_unlink.discard(spooled)
                        spooled.unlink(missing_ok=True)
                else:
                    self._spool_refs[spooled] = left

    def write_new_file(self, path: str, data: bytes, max_bytes: int) -> None:
        if len(data) > max_bytes:
            raise ValueError(f"上传文件超过 {max_bytes // (1024 * 1024)} MiB。")
        client = require_smbclient()
        with client.open_file(path, "xb", **self.opts) as out:
            out.write(data)

    def delete_file(self, path: str) -> None:
        client = require_smbclient()
        client.remove(path, **self.opts)

    def close(self) -> None:
        with self._cache_lock:
            self._archive_cache.clear()
            self._inflight_archive_locks.clear()
            for spooled in list(self._spool_cache.values()):
                if self._spool_refs.get(spooled, 0) > 0:
                    self._pending_unlink.add(spooled)
                else:
                    spooled.unlink(missing_ok=True)
            self._spool_cache.clear()
            for pending in list(self._pending_unlink):
                if self._spool_refs.get(pending, 0) == 0:
                    pending.unlink(missing_ok=True)
                    self._pending_unlink.discard(pending)
        cache = self.opts.get("connection_cache")
        if cache is not None and smbclient is not None:
            try:
                smbclient.reset_connection_cache(False, connection_cache=cache)
            except Exception:
                pass
        self.opts.clear()


class LocalBackend(StorageBackend):
    """Sandboxed local filesystem backend restricted to ``root_path``."""

    protocol = "local"

    def __init__(self, root: Path) -> None:
        self._root = root.resolve()
        self.root_path = f"local://{self._root.as_posix()}"
        self._zip_lock = threading.Lock()
        self._zip_pool: OrderedDict[str, tuple[int, int, threading.Lock, zipfile.ZipFile]] = OrderedDict()

    def _resolve(self, path: str) -> Path:
        raw = path[8:] if path.startswith("local://") else path
        candidate = Path(raw).resolve()
        if candidate != self._root and not candidate.is_relative_to(self._root):
            raise ValueError("禁止访问根目录之外的文件。")
        return candidate

    def join(self, parent: str, child: str) -> str:
        safe = _validate_child_segment(child)
        target = self._resolve(str(self._resolve(parent) / safe))
        return f"local://{target.as_posix()}"

    def dirname(self, path: str) -> str:
        target = self._resolve(path).parent
        return f"local://{target.as_posix()}"

    def basename(self, path: str) -> str:
        raw = path[8:] if path.startswith("local://") else path
        return Path(raw).name

    def relative_path(self, path: str) -> str:
        target = self._resolve(path)
        return target.relative_to(self._root).as_posix()

    def list_dir(self, path: str) -> list[DirEntry]:
        directory = self._resolve(path)
        entries: list[DirEntry] = []
        with os.scandir(directory) as it:
            for item in it:
                # Skip symlinks that escape root
                if item.is_symlink():
                    try:
                        self._resolve(item.path)
                    except ValueError:
                        continue
                is_dir = item.is_dir(follow_symlinks=False)
                is_file = item.is_file(follow_symlinks=False)
                mtime_ns = 0
                size = 0
                if is_file:
                    try:
                        st = item.stat(follow_symlinks=False)
                        mtime_ns = int(st.st_mtime_ns)
                        size = int(st.st_size)
                    except OSError:
                        pass
                entries.append(
                    DirEntry(
                        name=item.name,
                        is_dir=is_dir,
                        is_file=is_file,
                        mtime_ns=mtime_ns,
                        size=size,
                    )
                )
        return entries

    def read_bytes(self, path: str, max_bytes: int) -> bytes:
        target = self._resolve(path)
        with target.open("rb") as fh:
            data = fh.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError(f"文件超过 {max_bytes // (1024 * 1024)} MiB。")
        return data

    @contextlib.contextmanager
    def open_archive(self, path: str, max_bytes: int) -> Iterator[zipfile.ZipFile]:
        target = self._resolve(path)
        if target.stat().st_size > max_bytes:
            raise ValueError(f"压缩包超过 {max_bytes // (1024 * 1024)} MiB。")
        with zipfile.ZipFile(target, "r") as zf:
            yield zf

    @contextlib.contextmanager
    def open_archive_handle(self, path: str, max_bytes: int) -> Iterator[ArchiveHandle]:
        target = self._resolve(path)
        st = target.stat()
        if st.st_size > max_bytes:
            raise ValueError(f"压缩包超过 {max_bytes // (1024 * 1024)} MiB。")
        if target.suffix.lower() not in ZIP_EXTS:
            handle = open_path_archive(target)
            try:
                yield handle
            finally:
                handle.close()
            return

        pool_key = str(target)
        sig = (st.st_mtime_ns, st.st_size)
        evicted: tuple[threading.Lock, zipfile.ZipFile] | None = None
        with self._zip_lock:
            entry = self._zip_pool.get(pool_key)
            if entry is not None and (entry[0], entry[1]) == sig:
                self._zip_pool.move_to_end(pool_key)
                entry_lock, zf = entry[2], entry[3]
            else:
                if entry is not None:
                    evicted = (entry[2], entry[3])
                    self._zip_pool.pop(pool_key, None)
                zf = zipfile.ZipFile(target, "r")
                entry_lock = threading.Lock()
                self._zip_pool[pool_key] = (sig[0], sig[1], entry_lock, zf)
                if len(self._zip_pool) > _LOCAL_ZIP_POOL_SIZE:
                    _, old = self._zip_pool.popitem(last=False)
                    if evicted is None:
                        evicted = (old[2], old[3])
            entry_lock.acquire()
        if evicted is not None:
            with evicted[0]:
                try:
                    evicted[1].close()
                except Exception:
                    pass
        try:
            yield ArchiveHandle(zip_obj=zf, owns_zip=False)
        finally:
            entry_lock.release()

    def close(self) -> None:
        with self._zip_lock:
            entries = list(self._zip_pool.values())
            self._zip_pool.clear()
        for _mtime, _size, entry_lock, zf in entries:
            with entry_lock:
                try:
                    zf.close()
                except Exception:
                    pass

    def write_new_file(self, path: str, data: bytes, max_bytes: int) -> None:
        if len(data) > max_bytes:
            raise ValueError(f"上传文件超过 {max_bytes // (1024 * 1024)} MiB。")
        target = self._resolve(path)
        with target.open("xb") as out:
            out.write(data)

    def commit_bytes(self, path: str, old: bytes, data: bytes, max_bytes: int) -> str:
        if len(data) > max_bytes:
            raise ValueError("编辑结果超出容量限制。")
        if data == old:
            raise ValueError("内容没有变化。")

        target = self._resolve(path)
        base = target.parent
        suffix = _backup_suffix()
        backup = base / f".{target.name}.{suffix}.bak"
        temp = base / f".moyu-{suffix}.tmp"
        created = False
        try:
            with temp.open("xb") as out:
                created = True
                out.write(data)
            if temp.read_bytes() != data:
                raise ValueError("临时文件校验失败。")
            with backup.open("xb") as out:
                out.write(old)
            if backup.read_bytes() != old:
                raise ValueError("备份校验失败。")
            if target.read_bytes() != old:
                raise ValueError("原件已经改变，请重新打开。")
            os.replace(temp, target)
            created = False
        finally:
            if created:
                try:
                    temp.unlink(missing_ok=True)
                except OSError:
                    pass
        return backup.name

    def delete_file(self, path: str) -> None:
        target = self._resolve(path)
        target.unlink()


class WebDAVBackend(StorageBackend):
    """WebDAV backend using stdlib HTTP client and lxml XML parsing."""

    protocol = "webdav"

    def __init__(
        self,
        root_url: str,
        user: str,
        password: str,
        verify_tls: bool = True,
        timeout: int = 15,
    ) -> None:
        self.root_path = root_url
        self._parsed = urllib.parse.urlsplit(root_url)
        self._verify_tls = verify_tls
        self._timeout = timeout
        self._headers: dict[str, str] = {}
        if user or password:
            token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
            self._headers["Authorization"] = f"Basic {token}"
        self._archive_cache: OrderedDict[str, bytes] = OrderedDict()
        self._spool_cache: OrderedDict[str, Path] = OrderedDict()
        self._cache_lock = threading.Lock()
        self._spool_refs: dict[Path, int] = {}
        self._pending_unlink: set[Path] = set()
        self._inflight_archive_locks: dict[str, threading.Lock] = {}
        self._tls = threading.local()
        self._conns_lock = threading.Lock()
        self._all_conns: set[http.client.HTTPConnection] = set()

    def _get_archive_lock(self, path: str) -> threading.Lock:
        with self._cache_lock:
            lk = self._inflight_archive_locks.get(path)
            if lk is None:
                lk = threading.Lock()
                self._inflight_archive_locks[path] = lk
            return lk

    def _encode_url_path(self, path: str) -> str:
        parts = urllib.parse.urlsplit(path)
        return urllib.parse.quote(parts.path, safe="/")

    def _new_connection(self) -> http.client.HTTPConnection:
        host = self._parsed.hostname or ""
        port = self._parsed.port
        if self._parsed.scheme == "https":
            ctx = ssl.create_default_context()
            if not self._verify_tls:
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                host, port or 443, timeout=self._timeout, context=ctx
            )
        else:
            conn = http.client.HTTPConnection(host, port or 80, timeout=self._timeout)
        with self._conns_lock:
            self._all_conns.add(conn)
        return conn

    def _drop_thread_conn(self) -> None:
        conn = getattr(self._tls, "conn", None)
        if conn is not None:
            self._tls.conn = None
            with self._conns_lock:
                self._all_conns.discard(conn)
            try:
                conn.close()
            except Exception:
                pass

    def _request(
        self,
        method: str,
        url: str,
        body: bytes | None = None,
        extra_headers: dict[str, str] | None = None,
        max_response_bytes: int | None = None,
    ) -> tuple[int, bytes]:
        headers = dict(self._headers)
        headers["Connection"] = "keep-alive"
        if extra_headers:
            headers.update(extra_headers)
        req_path = self._encode_url_path(url)
        _check_header_safe(req_path)
        for hk, hv in headers.items():
            _check_header_safe(hk)
            _check_header_safe(hv)

        idempotent = method.upper() in ("GET", "HEAD", "PROPFIND")
        attempts = 2 if idempotent else 1
        last_exc: Exception | None = None
        for _attempt in range(attempts):
            conn = getattr(self._tls, "conn", None)
            if conn is None:
                conn = self._new_connection()
                self._tls.conn = conn
            try:
                conn.request(method, req_path, body=body, headers=headers)
                resp = conn.getresponse()
                if max_response_bytes is not None:
                    data = resp.read(max_response_bytes + 1)
                    if len(data) > max_response_bytes:
                        self._drop_thread_conn()
                        raise ValueError(
                            f"文件超过 {max_response_bytes // (1024 * 1024)} MiB。"
                        )
                else:
                    data = resp.read()
                status = resp.status
                if resp.will_close:
                    self._drop_thread_conn()
                return status, data
            except (
                http.client.RemoteDisconnected,
                http.client.BadStatusLine,
                BrokenPipeError,
                ConnectionResetError,
            ) as exc:
                self._drop_thread_conn()
                last_exc = exc
                continue
            except Exception:
                self._drop_thread_conn()
                raise
        assert last_exc is not None
        raise last_exc

    def _build_url(self, decoded_path: str) -> str:
        scheme = self._parsed.scheme
        hostname = self._parsed.hostname or ""
        host_str = f"[{hostname}]" if ":" in hostname else hostname
        port_str = f":{self._parsed.port}" if self._parsed.port else ""
        return f"{scheme}://{host_str}{port_str}{decoded_path}"

    def join(self, parent: str, child: str) -> str:
        safe = _validate_child_segment(child)
        base = urllib.parse.urlsplit(parent).path.rstrip("/")
        return self._build_url(f"{base}/{safe}")

    def dirname(self, path: str) -> str:
        p = urllib.parse.urlsplit(path).path.rstrip("/")
        parent = posixpath.dirname(p)
        if not parent.endswith("/"):
            parent += "/"
        return self._build_url(parent)

    def basename(self, path: str) -> str:
        return posixpath.basename(urllib.parse.urlsplit(path).path.rstrip("/"))

    def relative_path(self, path: str) -> str:
        root_p = urllib.parse.urlsplit(self.root_path).path.rstrip("/") + "/"
        cur_p = urllib.parse.urlsplit(path).path
        if cur_p.startswith(root_p):
            return cur_p[len(root_p) :]
        return posixpath.basename(cur_p.rstrip("/"))

    def list_dir(self, path: str) -> list[DirEntry]:
        target = path if path.endswith("/") else path + "/"
        propfind_body = (
            b'<?xml version="1.0" encoding="utf-8"?>'
            b'<d:propfind xmlns:d="DAV:"><d:prop>'
            b'<d:resourcetype/><d:getcontentlength/><d:getlastmodified/>'
            b'</d:prop></d:propfind>'
        )
        status, data = self._request(
            "PROPFIND",
            target,
            body=propfind_body,
            extra_headers={"Depth": "1", "Content-Type": "application/xml; charset=utf-8"},
            max_response_bytes=8 * 1024 * 1024,
        )
        if status == 401:
            raise PermissionError("WebDAV authentication failed")
        if status == 403:
            raise PermissionError("WebDAV access denied")
        if status not in (200, 207):
            raise OSError(f"WebDAV PROPFIND failed with HTTP {status}")

        parser = ET.XMLParser(resolve_entities=False, no_network=True)
        root = ET.fromstring(data, parser)
        target_path = urllib.parse.unquote(urllib.parse.urlsplit(target).path).rstrip("/")

        entries: list[DirEntry] = []
        for response in root.xpath(".//d:response", namespaces=_DAV_NS):
            href_el = response.find("d:href", namespaces=_DAV_NS)
            if href_el is None or not href_el.text:
                continue
            href_path = urllib.parse.unquote(urllib.parse.urlsplit(href_el.text).path)
            norm = href_path.rstrip("/")
            if norm == target_path:
                continue
            name = posixpath.basename(norm)
            if not name or name in (".", ".."):
                continue
            is_dir = bool(
                response.xpath(
                    ".//d:prop/d:resourcetype/d:collection", namespaces=_DAV_NS
                )
            )
            mtime_ns = 0
            size = 0
            if not is_dir:
                len_els = response.xpath(".//d:prop/d:getcontentlength", namespaces=_DAV_NS)
                if len_els and len_els[0].text:
                    try:
                        size = int(len_els[0].text.strip())
                    except ValueError:
                        pass
                mod_els = response.xpath(".//d:prop/d:getlastmodified", namespaces=_DAV_NS)
                if mod_els and mod_els[0].text:
                    try:
                        dt = email.utils.parsedate_to_datetime(mod_els[0].text.strip())
                        mtime_ns = int(dt.timestamp() * 1_000_000_000)
                    except Exception:
                        pass
            entries.append(
                DirEntry(
                    name=name,
                    is_dir=is_dir,
                    is_file=not is_dir,
                    mtime_ns=mtime_ns,
                    size=size,
                )
            )
        return entries

    def read_bytes(self, path: str, max_bytes: int) -> bytes:
        status, data = self._request("GET", path, max_response_bytes=max_bytes)
        if status == 401:
            raise PermissionError("WebDAV authentication failed")
        if status == 403:
            raise PermissionError("WebDAV access denied")
        if status != 200:
            raise OSError(f"WebDAV GET failed with HTTP {status}")
        return data

    @contextlib.contextmanager
    def open_archive(self, path: str, max_bytes: int) -> Iterator[zipfile.ZipFile]:
        with self._cache_lock:
            data = self._archive_cache.get(path)
            if data is not None:
                self._archive_cache.move_to_end(path)
        if data is None:
            data = self.read_bytes(path, max_bytes)
            with self._cache_lock:
                self._archive_cache[path] = data
                self._archive_cache.move_to_end(path)
                if len(self._archive_cache) > _ARCHIVE_CACHE_SIZE:
                    self._archive_cache.popitem(last=False)
        with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
            yield zf

    def commit_bytes(self, path: str, old: bytes, data: bytes, max_bytes: int) -> str:
        if len(data) > max_bytes:
            raise ValueError("编辑结果超出容量限制。")
        if data == old:
            raise ValueError("内容没有变化。")

        base = self.dirname(path)
        name = self.basename(path)
        suffix = _backup_suffix()
        backup_url = self.join(base, f".{name}.{suffix}.bak")
        temp_url = self.join(base, f".moyu-{suffix}.tmp")
        created = False
        try:
            st, _ = self._request(
                "PUT",
                temp_url,
                body=data,
                extra_headers={"Content-Type": "application/octet-stream"},
            )
            if st not in (200, 201, 204):
                raise ValueError("WebDAV 写入临时文件失败。")
            created = True
            if self.read_bytes(temp_url, max_bytes) != data:
                raise ValueError("临时文件校验失败。")
            st, _ = self._request(
                "PUT",
                backup_url,
                body=old,
                extra_headers={"Content-Type": "application/octet-stream"},
            )
            if st not in (200, 201, 204):
                raise ValueError("WebDAV 创建备份失败。")
            if self.read_bytes(backup_url, max_bytes) != old:
                raise ValueError("备份校验失败。")
            if self.read_bytes(path, max_bytes) != old:
                raise ValueError("原件已经改变，请重新打开。")
            dest_header = self._encode_url_path(path)
            dest_full = self._build_url(dest_header)
            st, _ = self._request(
                "MOVE",
                temp_url,
                extra_headers={"Destination": dest_full, "Overwrite": "T"},
            )
            if st not in (200, 201, 204):
                raise ValueError("WebDAV 替换原件失败。")
            created = False
        finally:
            if created:
                try:
                    self._request("DELETE", temp_url)
                except Exception:
                    pass
        return f".{name}.{suffix}.bak"

    @contextlib.contextmanager
    def open_archive_handle(self, path: str, max_bytes: int) -> Iterator[ArchiveHandle]:
        if path.lower().endswith(ZIP_EXTS):
            with self._cache_lock:
                data = self._archive_cache.get(path)
                if data is not None:
                    self._archive_cache.move_to_end(path)
            if data is None:
                with self._get_archive_lock(path):
                    with self._cache_lock:
                        data = self._archive_cache.get(path)
                        if data is not None:
                            self._archive_cache.move_to_end(path)
                    if data is None:
                        data = self.read_bytes(path, max_bytes)
                        with self._cache_lock:
                            self._archive_cache[path] = data
                            self._archive_cache.move_to_end(path)
                            if len(self._archive_cache) > _ARCHIVE_CACHE_SIZE:
                                self._archive_cache.popitem(last=False)
            handle = open_bytes_zip(data)
            try:
                yield handle
            finally:
                handle.close()
            return

        with self._cache_lock:
            spooled = self._spool_cache.get(path)
            if spooled is not None and spooled.exists():
                self._spool_cache.move_to_end(path)
                self._spool_refs[spooled] = self._spool_refs.get(spooled, 0) + 1
            else:
                spooled = None
        if spooled is None:
            with self._get_archive_lock(path):
                with self._cache_lock:
                    spooled = self._spool_cache.get(path)
                    if spooled is not None and spooled.exists():
                        self._spool_cache.move_to_end(path)
                        self._spool_refs[spooled] = self._spool_refs.get(spooled, 0) + 1
                    else:
                        spooled = None
                if spooled is None:
                    data = self.read_bytes(path, max_bytes)
                    suffix = posixpath.splitext(path)[1].lower() or ".bin"
                    fd, tmp_name = tempfile.mkstemp(prefix="moyu-dav-", suffix=suffix)
                    os.close(fd)
                    spooled = Path(tmp_name)
                    spooled.write_bytes(data)
                    with self._cache_lock:
                        self._spool_cache[path] = spooled
                        self._spool_cache.move_to_end(path)
                        self._spool_refs[spooled] = self._spool_refs.get(spooled, 0) + 1
                        if len(self._spool_cache) > 2:
                            _, old_path = self._spool_cache.popitem(last=False)
                            if self._spool_refs.get(old_path, 0) > 0:
                                self._pending_unlink.add(old_path)
                            else:
                                old_path.unlink(missing_ok=True)
        handle = open_path_archive(spooled)
        try:
            yield handle
        finally:
            handle.close()
            with self._cache_lock:
                left = max(0, self._spool_refs.get(spooled, 1) - 1)
                if left == 0:
                    self._spool_refs.pop(spooled, None)
                    if spooled in self._pending_unlink:
                        self._pending_unlink.discard(spooled)
                        spooled.unlink(missing_ok=True)
                else:
                    self._spool_refs[spooled] = left

    def write_new_file(self, path: str, data: bytes, max_bytes: int) -> None:
        if len(data) > max_bytes:
            raise ValueError(f"上传文件超过 {max_bytes // (1024 * 1024)} MiB。")
        st_check, _ = self._request("HEAD", path)
        if st_check == 200:
            raise FileExistsError("同名文件已存在。")
        st, _ = self._request(
            "PUT",
            path,
            body=data,
            extra_headers={"Content-Type": "application/octet-stream"},
        )
        if st not in (200, 201, 204):
            raise ValueError(f"WebDAV 上传失败（HTTP {st}）。")

    def delete_file(self, path: str) -> None:
        st, _ = self._request("DELETE", path)
        if st not in (200, 202, 204, 404):
            raise OSError(f"WebDAV DELETE failed with HTTP {st}")

    def close(self) -> None:
        with self._conns_lock:
            conns = list(self._all_conns)
            self._all_conns.clear()
        for conn in conns:
            try:
                conn.close()
            except Exception:
                pass
        with self._cache_lock:
            self._archive_cache.clear()
            self._inflight_archive_locks.clear()
            for spooled in list(self._spool_cache.values()):
                if self._spool_refs.get(spooled, 0) > 0:
                    self._pending_unlink.add(spooled)
                else:
                    spooled.unlink(missing_ok=True)
            self._spool_cache.clear()
            for pending in list(self._pending_unlink):
                if self._spool_refs.get(pending, 0) == 0:
                    pending.unlink(missing_ok=True)
                    self._pending_unlink.discard(pending)
        self._headers.clear()


def create_backend(
    path: str,
    user: str,
    password: str,
    config: Config,
    protocol: str | None = None,
    allowed_local_roots: tuple[Path, ...] | None = None,
) -> StorageBackend:
    """Validate parameters and instantiate the matching StorageBackend."""
    proto = detect_protocol(path, protocol)
    if proto == "local":
        resolved = validate_local_path(path, config, allowed_roots=allowed_local_roots)
        return LocalBackend(resolved)
    if proto == "webdav":
        url = validate_webdav_url(path, config)
        return WebDAVBackend(
            url, user, password, verify_tls=config.webdav_verify_tls
        )
    if not user or not password:
        raise ValueError("请输入 SMB 账号和密码。")
    smb_path = validate_smb_path(path, config)
    return SMBBackend(smb_path, user, password)
