"""Unified logical libraries with multiple storage sources (Local / SMB / WebDAV)."""

from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any

from aiohttp import web
from cryptography.fernet import Fernet, InvalidToken

from moyu.accounts import fail
from moyu.config import Config
from moyu.db import Database
from moyu.storage import (
    resolve_user_local_roots,
    validate_smb_path,
    validate_webdav_url,
)

_SAFE_USER_RE = re.compile(r"^[\w.-]{1,40}$")
_VALID_PROTOCOLS = frozenset({"local", "smb", "webdav"})


def _safe_chmod(path: Path, mode: int) -> None:
    if os.name == "posix":
        try:
            path.chmod(mode)
        except OSError:
            pass


def get_shared_key(state_dir: Path) -> Fernet:
    """Load or create the server-side Fernet key for admin-managed shared credentials."""
    key_file = Path(state_dir) / ".shared_key"
    if key_file.exists():
        raw = key_file.read_bytes().strip()
        if raw:
            return Fernet(raw)
    raw = Fernet.generate_key()
    key_file.parent.mkdir(parents=True, exist_ok=True)
    key_file.write_bytes(raw)
    _safe_chmod(key_file, 0o600)
    return Fernet(raw)


def validate_library_local_path(
    raw_path: str,
    allowed_roots: tuple[Path, ...],
    allow_missing: bool = False,
) -> Path:
    """Validate a local library path strictly within *allowed_roots*.

    When *allow_missing* is True, symlink safety is verified on the deepest
    existing ancestor so admins can pre-register paths before Docker mounting.
    """
    if not allowed_roots:
        raise ValueError("当前账号没有可用的本地目录权限。")

    cleaned = raw_path.strip()
    if cleaned.lower().startswith("local://"):
        cleaned = cleaned[8:]
    if not cleaned or "\x00" in cleaned:
        raise ValueError("无效的本地目录路径。")

    segments = [seg for seg in re.split(r"[\\/]+", cleaned) if seg]
    if any(seg in (".", "..") for seg in segments):
        raise ValueError("本地目录路径不能包含 . 或 .. 跳转段。")

    roots = [root.resolve() for root in allowed_roots]
    candidate = Path(cleaned)
    if not candidate.is_absolute():
        if len(roots) == 1:
            candidate = roots[0] / candidate
        else:
            raise ValueError("配置了多个本地根目录，请填写完整绝对路径。")

    # Symlink-safe check on the deepest existing ancestor
    ancestor = candidate
    while not ancestor.exists() and ancestor != ancestor.parent:
        ancestor = ancestor.parent
    resolved_ancestor = ancestor.resolve()
    if not any(
        resolved_ancestor == root or resolved_ancestor.is_relative_to(root)
        for root in roots
    ):
        raise ValueError("目录不在允许的本地根目录范围内。")

    resolved = candidate.resolve()
    if not any(resolved == root or resolved.is_relative_to(root) for root in roots):
        raise ValueError("目录不在允许的本地根目录范围内。")

    if not allow_missing and (not resolved.exists() or not resolved.is_dir()):
        raise ValueError("本地目录不存在或尚未挂载。")
    return resolved


def _norm_key(path_str: str) -> str:
    try:
        return str(Path(path_str).resolve()).lower()
    except OSError:
        return path_str.strip().lower()


def _dir_exists(proto: str, path_str: str) -> bool:
    if proto != "local":
        return True
    try:
        p = Path(path_str)
        return p.exists() and p.is_dir()
    except OSError:
        return False


def effective_user_local_roots(
    user_row: Any, config: Config, db: Database
) -> tuple[tuple[Path, ...], tuple[tuple[str, Path], ...]]:
    """Combine env/override local roots with admin-assigned local normal library sources."""
    base_roots, base_labels = resolve_user_local_roots(user_row, config)
    if user_row["admin"] or not config.local_roots:
        return base_roots, base_labels

    global_roots = tuple(r.resolve() for r in config.local_roots)
    seen: set[str] = set()
    roots: list[Path] = []
    labels: list[tuple[str, Path]] = []

    for label, p in base_labels:
        k = _norm_key(str(p))
        if k not in seen:
            seen.add(k)
            roots.append(p)
            labels.append((label, p))

    rows = db.execute(
        "SELECT l.name, ls.path FROM library_sources ls "
        "JOIN libraries l ON ls.library_id = l.id "
        "WHERE ls.protocol = 'local' AND l.owner = ? AND l.is_private = 0 "
        "ORDER BY ls.id ASC",
        (user_row["name"],),
    ).fetchall()
    for row in rows:
        try:
            resolved = Path(row["path"]).resolve()
        except OSError:
            continue
        if not any(resolved == r or resolved.is_relative_to(r) for r in global_roots):
            continue
        k = _norm_key(str(resolved))
        if k not in seen:
            seen.add(k)
            roots.append(resolved)
            labels.append((row["name"], resolved))

    return tuple(roots), tuple(labels)


def _parse_allowed_users(raw: str) -> list[str]:
    return [u.strip() for u in (raw or "").split(",") if u.strip()]


def _user_can_see_shared(row: Any, user_row: Any) -> bool:
    if user_row["admin"] or (row["created_by"] or "") == user_row["name"]:
        return True
    raw = str(row["allowed_users"] or "").strip()
    if raw in ("", "*"):
        return True
    return user_row["name"] in _parse_allowed_users(raw)


def _user_can_modify_library(row: Any, user_row: Any, session: dict[str, Any]) -> bool:
    owner = row["owner"] or ""
    created_by = row["created_by"] or ""
    is_private = bool(row["is_private"])
    if is_private:
        return bool(session.get("private_mode") and owner == user_row["name"])
    if owner and owner != user_row["name"]:
        return False
    if not owner:
        return bool(user_row["admin"] or created_by == user_row["name"])
    return bool(user_row["admin"] or created_by == user_row["name"] or owner == user_row["name"])


def _format_source_row(row: Any) -> dict[str, Any]:
    proto = row["protocol"]
    path_str = row["path"]
    return {
        "id": str(row["id"]),
        "protocol": proto,
        "path": path_str,
        "login": row["login"] or "",
        "has_pw": row["pw"] is not None,
        "exists": _dir_exists(proto, path_str),
    }


class LibrarySourceService:
    """Manages unified logical libraries and their storage sources."""

    def __init__(self, db: Database, config: Config) -> None:
        self.db = db
        self.config = config
        self.shared_key = get_shared_key(config.state_dir)

    def _decrypt_pw(self, row: Any, session: dict[str, Any]) -> str:
        blob = row["pw"]
        if not blob:
            return ""
        scope = row["pw_scope"] or ""
        cipher: Fernet | None
        if scope == "private":
            cipher = session.get("private_key")
        elif scope == "shared":
            cipher = self.shared_key
        else:
            cipher = session.get("key")
        if cipher is None:
            return ""
        try:
            return cipher.decrypt(blob).decode("utf-8")
        except (InvalidToken, UnicodeDecodeError):
            return ""

    def _list_source_rows(self, lib_id: int) -> list[Any]:
        return self.db.execute(
            "SELECT * FROM library_sources WHERE library_id = ? ORDER BY id ASC",
            (lib_id,),
        ).fetchall()

    def _format_library(self, row: Any, user_row: Any) -> dict[str, Any]:
        owner = row["owner"] or ""
        created_by = row["created_by"] or ""
        is_private = bool(row["is_private"])
        src_rows = self._list_source_rows(int(row["id"]))
        sources = [_format_source_row(sr) for sr in src_rows]
        if not sources:
            sources = [
                {
                    "id": "legacy",
                    "protocol": row["protocol"],
                    "path": row["path"],
                    "login": row["login"] or "",
                    "has_pw": row["pw"] is not None,
                    "exists": _dir_exists(row["protocol"], row["path"]),
                }
            ]
        primary = next((s for s in sources if s["exists"]), sources[0])
        ready_count = sum(1 for s in sources if s["exists"])
        source_count = len(sources)

        if not owner:
            managed = "shared"
        elif created_by and created_by != owner:
            managed = "admin"
        else:
            managed = "personal"

        if is_private:
            can_delete = owner == user_row["name"]
        elif not owner:
            can_delete = bool(user_row["admin"] or created_by == user_row["name"])
        else:
            can_delete = bool(
                owner == user_row["name"]
                and (user_row["admin"] or created_by == user_row["name"])
            )
        return {
            "id": str(row["id"]),
            "name": row["name"],
            "protocol": primary["protocol"],
            "path": primary["path"],
            "login": primary["login"],
            "has_pw": primary["has_pw"],
            "owner": owner,
            "allowed_users": row["allowed_users"] or "",
            "is_private": is_private,
            "managed": managed,
            "exists": ready_count > 0,
            "can_delete": can_delete,
            "sources": sources,
            "source_count": source_count,
            "ready_count": ready_count,
            "fault_count": source_count - ready_count,
        }

    def _admin_home_path(self, user_row: Any) -> Path | None:
        _env_roots, env_labels = resolve_user_local_roots(user_row, self.config)
        primary_admin = self.db.get_setting("primary_admin", "admin")
        if (
            user_row["admin"]
            and user_row["name"] == primary_admin
            and len(env_labels) == 1
            and env_labels[0][0] == str(env_labels[0][1])
        ):
            user_default = env_labels[0][1] / user_row["name"] / "default"
            legacy_default = env_labels[0][1] / "admin" / "default"
            if user_default.exists() or not legacy_default.exists():
                return user_default
            return legacy_default
        return None

    def _materialize_admin_home(self, user_row: Any) -> int:
        admin_home = self._admin_home_path(user_row)
        if admin_home is None:
            raise ValueError("书库不存在或无访问权限。")
        username = user_row["name"]
        norm_path = str(admin_home)
        existing = self.db.execute(
            "SELECT id FROM libraries WHERE owner = ? AND is_private = 0 AND path = ?",
            (username, norm_path),
        ).fetchone()
        if existing:
            return int(existing["id"])
        now = time.time()
        with self.db.conn:
            cur = self.db.execute(
                "INSERT INTO libraries("
                "name, protocol, path, login, pw, pw_scope, owner, allowed_users, "
                "is_private, created_by, stamp"
                ") VALUES('默认书库', 'local', ?, '', NULL, '', ?, '', 0, ?, ?)",
                (norm_path, username, username, now),
            )
            lib_id = int(cur.lastrowid)
            self.db.execute(
                "INSERT INTO library_sources(library_id, protocol, path, login, pw, pw_scope, stamp) "
                "VALUES(?, 'local', ?, '', NULL, '', ?)",
                (lib_id, norm_path, now),
            )
        return lib_id

    def _validate_and_encrypt_source(
        self,
        user_row: Any,
        session: dict[str, Any],
        payload: dict[str, Any],
        owner: str,
        is_private: bool,
    ) -> tuple[str, str, str, bytes | None, str]:
        proto = str(payload.get("protocol", "local")).strip().lower()
        if proto not in _VALID_PROTOCOLS:
            raise ValueError("不支持的存储协议。")
        raw_path = str(payload.get("path", "")).strip()
        if not raw_path or len(raw_path) > 500 or "\x00" in raw_path:
            raise ValueError("请填写有效的存储路径或地址。")

        is_admin = bool(user_row["admin"])
        username = user_row["name"]
        if proto == "smb":
            norm_path = validate_smb_path(raw_path, self.config)
            login = str(payload.get("login", payload.get("user", ""))).strip()[:120]
            raw_pw = payload.get("pw", "")
            if not isinstance(raw_pw, str):
                raise ValueError("无效的密码格式。")
        elif proto == "webdav":
            norm_path = validate_webdav_url(raw_path, self.config)
            login = str(payload.get("login", payload.get("user", ""))).strip()[:120]
            raw_pw = payload.get("pw", "")
            if not isinstance(raw_pw, str):
                raise ValueError("无效的密码格式。")
        else:
            if is_admin:
                path_obj = validate_library_local_path(
                    raw_path, self.config.local_roots, allow_missing=True
                )
            else:
                eff_roots, _ = effective_user_local_roots(
                    user_row, self.config, self.db
                )
                path_obj = validate_library_local_path(
                    raw_path, eff_roots, allow_missing=False
                )
            norm_path = str(path_obj)
            login = ""
            raw_pw = ""

        pw_blob: bytes | None = None
        pw_scope = ""
        if proto != "local" and raw_pw:
            if is_private:
                priv_key: Fernet | None = session.get("private_key")
                norm_key: Fernet | None = session.get("key")
                if priv_key is not None:
                    pw_blob = priv_key.encrypt(raw_pw.encode("utf-8"))
                    pw_scope = "private"
                elif norm_key is not None:
                    pw_blob = norm_key.encrypt(raw_pw.encode("utf-8"))
                    pw_scope = "normal"
                else:
                    raise PermissionError("当前会话无法加密独立空间书库凭据。")
            elif owner == "" or (is_admin and owner != username):
                pw_blob = self.shared_key.encrypt(raw_pw.encode("utf-8"))
                pw_scope = "shared"
            else:
                norm_key = session.get("key")
                if norm_key is None:
                    raise ValueError("当前会话无法加密普通书库凭据。")
                pw_blob = norm_key.encrypt(raw_pw.encode("utf-8"))
                pw_scope = "normal"
        return proto, norm_path, login, pw_blob, pw_scope

    def list_for_session(self, user_row: Any, session: dict[str, Any]) -> list[dict[str, Any]]:
        """List logical libraries visible to *session*, hiding private libraries unless private_mode."""
        private_mode = bool(session.get("private_mode"))
        username = user_row["name"]
        rows = self.db.execute(
            "SELECT * FROM libraries "
            "WHERE (owner = '' AND is_private = 0) "
            "   OR (owner = ? AND is_private = 0) "
            "   OR (owner = ? AND is_private = 1 AND ? = 1) "
            "ORDER BY is_private ASC, CASE WHEN owner = '' THEN 1 ELSE 0 END ASC, id ASC",
            (username, username, int(private_mode)),
        ).fetchall()

        items: list[dict[str, Any]] = []
        covered_local: set[str] = set()
        for row in rows:
            if (row["owner"] or "") == "" and not _user_can_see_shared(row, user_row):
                continue
            item = self._format_library(row, user_row)
            items.append(item)
            for src in item["sources"]:
                if src["protocol"] == "local":
                    covered_local.add(_norm_key(src["path"]))

        # Never leak a user's private local library path back out via env:<idx> in normal mode
        if not private_mode:
            priv_local_rows = self.db.execute(
                "SELECT ls.path FROM library_sources ls "
                "JOIN libraries l ON ls.library_id = l.id "
                "WHERE l.owner = ? AND l.is_private = 1 AND ls.protocol = 'local'",
                (username,),
            ).fetchall()
            for prow in priv_local_rows:
                covered_local.add(_norm_key(prow["path"]))

        # Append env / per-user root shortcuts not already represented by a DB row
        _env_roots, env_labels = resolve_user_local_roots(user_row, self.config)
        admin_home = self._admin_home_path(user_row)
        if (
            user_row["admin"]
            and len(env_labels) == 1
            and env_labels[0][0] == str(env_labels[0][1])
        ):
            if admin_home is not None and _norm_key(str(admin_home)) not in covered_local:
                exists = _dir_exists("local", str(admin_home))
                src_entry = {
                    "id": "env",
                    "protocol": "local",
                    "path": str(admin_home),
                    "login": "",
                    "has_pw": False,
                    "exists": exists,
                }
                items.append(
                    {
                        "id": "env:admin-home",
                        "name": "默认书库",
                        "protocol": "local",
                        "path": str(admin_home),
                        "login": "",
                        "has_pw": False,
                        "owner": username,
                        "allowed_users": "",
                        "is_private": False,
                        "managed": "env",
                        "exists": exists,
                        "can_delete": False,
                        "sources": [src_entry],
                        "source_count": 1,
                        "ready_count": 1 if exists else 0,
                        "fault_count": 0 if exists else 1,
                    }
                )
            return items

        for idx, (label, path_obj) in enumerate(env_labels):
            p_str = str(path_obj)
            if _norm_key(p_str) in covered_local:
                continue
            exists = _dir_exists("local", p_str)
            src_entry = {
                "id": "env",
                "protocol": "local",
                "path": p_str,
                "login": "",
                "has_pw": False,
                "exists": exists,
            }
            items.append(
                {
                    "id": f"env:{idx}",
                    "name": label if label != p_str else (path_obj.name or p_str),
                    "protocol": "local",
                    "path": p_str,
                    "login": "",
                    "has_pw": False,
                    "owner": "",
                    "allowed_users": "",
                    "is_private": False,
                    "managed": "env",
                    "exists": exists,
                    "can_delete": False,
                    "sources": [src_entry],
                    "source_count": 1,
                    "ready_count": 1 if exists else 0,
                    "fault_count": 0 if exists else 1,
                }
            )
        return items

    def list_virtual_sources(
        self,
        user_row: Any,
        session: dict[str, Any],
        only_private: bool = False,
        include_normal_for_private_items: bool = False,
    ) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
        """Return ``(ready_sources, initial_faults)`` expanded across all visible libraries."""
        entries = self.list_for_session(user_row, session)
        ready: list[dict[str, Any]] = []
        faults: list[dict[str, str]] = []
        for entry in entries:
            if only_private and not entry["is_private"] and not include_normal_for_private_items:
                continue
            try:
                resolved = self.resolve_for_connect(user_row, session, entry["id"])
            except ValueError:
                continue
            for src in resolved["sources"]:
                if src["protocol"] == "local" and not src["exists"]:
                    faults.append(
                        {
                            "name": entry["name"],
                            "protocol": src["protocol"],
                            "path": src["path"],
                            "error": "本地目录不存在或尚未挂载",
                        }
                    )
                    continue
                ready.append(
                    {
                        "id": entry["id"],
                        "source_id": src["id"],
                        "name": entry["name"],
                        "protocol": src["protocol"],
                        "path": src["path"],
                        "login": src["login"],
                        "pw": src["pw"],
                        "is_private": bool(entry["is_private"]),
                        "is_shared": bool(not entry["owner"]),
                        "allow_assigned_local": bool(src.get("allow_assigned_local")),
                    }
                )
        return ready, faults

    def list_for_admin(self, user_row: Any, session: dict[str, Any]) -> list[dict[str, Any]]:
        """Return public libraries and the admin's own libraries. Never leaks other users' libraries."""
        private_mode = bool(session.get("private_mode"))
        rows = self.db.execute(
            "SELECT * FROM libraries "
            "WHERE (owner = '' AND is_private = 0) "
            "   OR (owner = ? AND is_private = 0) "
            "   OR (owner = ? AND is_private = 1 AND ? = 1) "
            "ORDER BY is_private ASC, CASE WHEN owner = '' THEN 0 ELSE 1 END ASC, id ASC",
            (user_row["name"], user_row["name"], int(private_mode)),
        ).fetchall()
        return [self._format_library(row, user_row) for row in rows]

    def resolve_for_connect(
        self, user_row: Any, session: dict[str, Any], library_id: str
    ) -> dict[str, Any]:
        """Resolve and authorize a logical library ID and all its sources for ``POST /connect``."""
        cleaned_id = str(library_id or "").strip()
        if cleaned_id == "env:admin-home":
            admin_home = self._admin_home_path(user_row)
            if admin_home is None:
                raise ValueError("书库不存在或无访问权限。")
            exists = _dir_exists("local", str(admin_home))
            src = {
                "id": "env",
                "protocol": "local",
                "path": str(admin_home),
                "login": "",
                "pw": "",
                "exists": exists,
                "allow_assigned_local": True,
            }
            return {
                "id": cleaned_id,
                "name": "默认书库",
                "protocol": "local",
                "path": str(admin_home),
                "login": "",
                "pw": "",
                "is_private": False,
                "is_shared": False,
                "allow_assigned_local": True,
                "sources": [src],
            }
        if cleaned_id.startswith("env:"):
            try:
                idx = int(cleaned_id[4:])
            except ValueError as exc:
                raise ValueError("无效的书库编号。") from exc
            _env_roots, env_labels = resolve_user_local_roots(user_row, self.config)
            if not 0 <= idx < len(env_labels):
                raise ValueError("书库不存在或无访问权限。")
            label, path_obj = env_labels[idx]
            p_str = str(path_obj)
            src = {
                "id": "env",
                "protocol": "local",
                "path": p_str,
                "login": "",
                "pw": "",
                "exists": _dir_exists("local", p_str),
                "allow_assigned_local": True,
            }
            return {
                "id": cleaned_id,
                "name": label,
                "protocol": "local",
                "path": p_str,
                "login": "",
                "pw": "",
                "is_private": False,
                "is_shared": True,
                "allow_assigned_local": True,
                "sources": [src],
            }

        try:
            db_id = int(cleaned_id)
        except ValueError as exc:
            raise ValueError("无效的书库编号。") from exc

        row = self.db.execute(
            "SELECT * FROM libraries WHERE id = ?", (db_id,)
        ).fetchone()
        if not row:
            raise ValueError("书库不存在或无访问权限。")

        owner = row["owner"] or ""
        is_private = bool(row["is_private"])
        if is_private and (
            not session.get("private_mode") or owner != user_row["name"]
        ):
            raise ValueError("书库不存在或无访问权限。")
        if owner and owner != user_row["name"]:
            raise ValueError("书库不存在或无访问权限。")
        if not owner and not _user_can_see_shared(row, user_row):
            raise ValueError("书库不存在或无访问权限。")

        src_rows = self._list_source_rows(db_id)
        resolved_sources: list[dict[str, Any]] = []
        for sr in src_rows:
            resolved_sources.append(
                {
                    "id": str(sr["id"]),
                    "protocol": sr["protocol"],
                    "path": sr["path"],
                    "login": sr["login"] or "",
                    "pw": self._decrypt_pw(sr, session),
                    "exists": _dir_exists(sr["protocol"], sr["path"]),
                    "allow_assigned_local": sr["protocol"] == "local",
                }
            )
        if not resolved_sources:
            resolved_sources.append(
                {
                    "id": "legacy",
                    "protocol": row["protocol"],
                    "path": row["path"],
                    "login": row["login"] or "",
                    "pw": self._decrypt_pw(row, session),
                    "exists": _dir_exists(row["protocol"], row["path"]),
                    "allow_assigned_local": row["protocol"] == "local",
                }
            )
        primary = next((s for s in resolved_sources if s["exists"]), resolved_sources[0])
        return {
            "id": str(row["id"]),
            "name": row["name"],
            "protocol": primary["protocol"],
            "path": primary["path"],
            "login": primary["login"],
            "pw": primary["pw"],
            "is_private": is_private,
            "is_shared": bool(not owner),
            "allow_assigned_local": primary["allow_assigned_local"],
            "sources": resolved_sources,
        }

    def create_library(
        self, user_row: Any, session: dict[str, Any], payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Validate and create a logical library along with its initial storage source."""
        name = str(payload.get("name", "")).strip()
        if not 1 <= len(name) <= 40 or "\x00" in name:
            raise ValueError("书库名称需为 1 至 40 个字符。")

        is_private = bool(payload.get("is_private"))
        is_admin = bool(user_row["admin"])
        username = user_row["name"]

        if is_private and not (
            session.get("private_mode") or bool(user_row["private_verifier"])
        ):
            raise PermissionError("请先在「管理中心 → 账号与数据」设置独立空间密码。")

        if is_private:
            owner = username
            allowed_users = ""
        elif not is_admin:
            if payload.get("is_public"):
                owner = ""
                raw_allowed = str(payload.get("allowed_users", "")).strip()
                if len(raw_allowed) > 500 or "\x00" in raw_allowed:
                    raise ValueError("授权用户列表过长或无效。")
                allowed_users = raw_allowed
            else:
                owner = username
                allowed_users = ""
        else:
            raw_owner = str(payload.get("owner", "")).strip()
            if raw_owner:
                if not _SAFE_USER_RE.match(raw_owner):
                    raise ValueError("无效的所属用户名。")
                exists = self.db.execute(
                    "SELECT 1 FROM users WHERE name = ?", (raw_owner,)
                ).fetchone()
                if not exists:
                    raise ValueError(f"用户不存在：{raw_owner}")
                owner = raw_owner
                allowed_users = ""
            else:
                owner = ""
                raw_allowed = str(payload.get("allowed_users", "")).strip()
                if len(raw_allowed) > 500 or "\x00" in raw_allowed:
                    raise ValueError("授权用户列表过长或无效。")
                allowed_users = raw_allowed

        proto, norm_path, login, pw_blob, pw_scope = self._validate_and_encrypt_source(
            user_row, session, payload, owner, is_private
        )
        if proto == "local" and is_admin and payload.get("create_dir"):
            Path(norm_path).mkdir(parents=True, exist_ok=True)

        now = time.time()
        with self.db.conn:
            cur = self.db.execute(
                "INSERT INTO libraries("
                "name, protocol, path, login, pw, pw_scope, owner, allowed_users, "
                "is_private, created_by, stamp"
                ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    name,
                    proto,
                    norm_path,
                    login,
                    pw_blob,
                    pw_scope,
                    owner,
                    allowed_users,
                    int(is_private),
                    username,
                    now,
                ),
            )
            lib_id = int(cur.lastrowid)
            self.db.execute(
                "INSERT INTO library_sources(library_id, protocol, path, login, pw, pw_scope, stamp) "
                "VALUES(?, ?, ?, ?, ?, ?, ?)",
                (lib_id, proto, norm_path, login, pw_blob, pw_scope, now),
            )
        row = self.db.execute(
            "SELECT * FROM libraries WHERE id = ?", (lib_id,)
        ).fetchone()
        return self._format_library(row, user_row)

    def add_source(
        self,
        user_row: Any,
        session: dict[str, Any],
        raw_lib_id: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Append a new storage source to an existing logical library."""
        cleaned_id = str(raw_lib_id or "").strip()
        if cleaned_id == "env:admin-home":
            db_id = self._materialize_admin_home(user_row)
        else:
            try:
                db_id = int(cleaned_id)
            except ValueError as exc:
                raise ValueError("该默认书库暂不支持直接追加存储源。") from exc

        row = self.db.execute("SELECT * FROM libraries WHERE id = ?", (db_id,)).fetchone()
        if not row:
            raise ValueError("书库不存在。")
        owner = row["owner"] or ""
        is_private = bool(row["is_private"])
        if is_private and (not session.get("private_mode") or owner != user_row["name"]):
            raise ValueError("书库不存在。")
        if owner and owner != user_row["name"]:
            raise ValueError("书库不存在。")
        if not _user_can_modify_library(row, user_row, session):
            raise PermissionError("无权修改该书库的存储源。")

        proto, norm_path, login, pw_blob, pw_scope = self._validate_and_encrypt_source(
            user_row, session, payload, owner, is_private
        )
        dup = self.db.execute(
            "SELECT 1 FROM library_sources WHERE library_id = ? AND protocol = ? AND path = ?",
            (db_id, proto, norm_path),
        ).fetchone()
        if dup:
            raise ValueError("该存储源已在此书库中存在。")

        with self.db.conn:
            self.db.execute(
                "INSERT INTO library_sources(library_id, protocol, path, login, pw, pw_scope, stamp) "
                "VALUES(?, ?, ?, ?, ?, ?, ?)",
                (db_id, proto, norm_path, login, pw_blob, pw_scope, time.time()),
            )
        return self._format_library(row, user_row)

    def delete_source(
        self,
        user_row: Any,
        session: dict[str, Any],
        lib_id: int,
        source_id: int,
    ) -> dict[str, Any]:
        """Remove a storage source from a library (must keep at least 1)."""
        row = self.db.execute("SELECT * FROM libraries WHERE id = ?", (lib_id,)).fetchone()
        if not row:
            raise ValueError("书库不存在。")
        owner = row["owner"] or ""
        is_private = bool(row["is_private"])
        if is_private and (not session.get("private_mode") or owner != user_row["name"]):
            raise ValueError("书库不存在。")
        if owner and owner != user_row["name"]:
            raise ValueError("书库不存在。")
        if not _user_can_modify_library(row, user_row, session):
            raise PermissionError("无权修改该书库的存储源。")

        src_rows = self._list_source_rows(lib_id)
        if len(src_rows) <= 1:
            raise ValueError("书库至少需保留一个存储源；如需移除请直接删除整个书库。")
        target = next((sr for sr in src_rows if int(sr["id"]) == source_id), None)
        if target is None:
            raise ValueError("存储源不存在。")

        with self.db.conn:
            self.db.execute(
                "DELETE FROM library_sources WHERE id = ? AND library_id = ?",
                (source_id, lib_id),
            )
            remaining = self._list_source_rows(lib_id)
            if remaining:
                first = remaining[0]
                self.db.execute(
                    "UPDATE libraries SET protocol = ?, path = ?, login = ?, pw = ?, pw_scope = ? "
                    "WHERE id = ?",
                    (first["protocol"], first["path"], first["login"], first["pw"], first["pw_scope"], lib_id),
                )
        updated = self.db.execute("SELECT * FROM libraries WHERE id = ?", (lib_id,)).fetchone()
        return self._format_library(updated, user_row)

    def mkdir_source(
        self,
        user_row: Any,
        session: dict[str, Any],
        raw_lib_id: str,
        raw_source_id: str,
    ) -> dict[str, Any]:
        """Create an empty local directory on demand for an unready source (admin only)."""
        if not user_row["admin"]:
            raise PermissionError("需要管理员权限。")
        cleaned_id = str(raw_lib_id or "").strip()
        if cleaned_id == "env:admin-home":
            admin_home = self._admin_home_path(user_row)
            if admin_home is None:
                raise ValueError("书库不存在或无访问权限。")
            target = validate_library_local_path(
                str(admin_home), self.config.local_roots, allow_missing=True
            )
            target.mkdir(parents=True, exist_ok=True)
            return next(
                x for x in self.list_for_session(user_row, session) if x["id"] == "env:admin-home"
            )

        try:
            lib_id = int(cleaned_id)
            src_id = int(str(raw_source_id).strip())
        except ValueError as exc:
            raise ValueError("无效的书库或存储源编号。") from exc

        row = self.db.execute("SELECT * FROM libraries WHERE id = ?", (lib_id,)).fetchone()
        if not row:
            raise ValueError("书库不存在。")
        owner = row["owner"] or ""
        is_private = bool(row["is_private"])
        if is_private and (not session.get("private_mode") or owner != user_row["name"]):
            raise ValueError("书库不存在。")
        if owner and owner != user_row["name"]:
            raise ValueError("书库不存在。")

        sr = self.db.execute(
            "SELECT * FROM library_sources WHERE id = ? AND library_id = ?",
            (src_id, lib_id),
        ).fetchone()
        if not sr:
            raise ValueError("存储源不存在。")
        if sr["protocol"] != "local":
            raise ValueError("仅支持为本地目录创建空文件夹。")

        target = validate_library_local_path(
            sr["path"], self.config.local_roots, allow_missing=True
        )
        target.mkdir(parents=True, exist_ok=True)
        return self._format_library(row, user_row)

    def delete_library(
        self, user_row: Any, session: dict[str, Any], lib_id: int
    ) -> None:
        row = self.db.execute(
            "SELECT * FROM libraries WHERE id = ?", (lib_id,)
        ).fetchone()
        if not row:
            raise ValueError("书库不存在。")
        owner = row["owner"] or ""
        created_by = row["created_by"] or ""
        is_private = bool(row["is_private"])
        if is_private:
            if not session.get("private_mode") or owner != user_row["name"]:
                raise ValueError("书库不存在。")
        elif owner and owner != user_row["name"]:
            raise ValueError("书库不存在。")
        elif not owner:
            if not (user_row["admin"] or created_by == user_row["name"]):
                raise PermissionError("无权删除该书库。")
        elif not (user_row["admin"] or created_by == user_row["name"]):
            raise PermissionError("无权删除该书库。")
        with self.db.conn:
            self.db.execute("DELETE FROM library_sources WHERE library_id = ?", (lib_id,))
            self.db.execute("DELETE FROM libraries WHERE id = ?", (lib_id,))

    def create_default_home_for_user(
        self,
        username: str,
        custom_path: str | None = None,
        created_by: str = "admin",
    ) -> dict[str, Any] | None:
        """Create and bind a default local ``默认书库`` directory (``<root>/<user>/default``)."""
        if not self.config.local_roots:
            return None
        if not _SAFE_USER_RE.match(username) or username in (".", ".."):
            return None
        if custom_path and custom_path.strip():
            target = validate_library_local_path(
                custom_path.strip(), self.config.local_roots, allow_missing=True
            )
        else:
            target = (self.config.local_roots[0] / username / "default").resolve()
            root = self.config.local_roots[0].resolve()
            if not target.is_relative_to(root):
                return None
        try:
            target.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        now = time.time()
        with self.db.conn:
            cur = self.db.execute(
                "INSERT INTO libraries("
                "name, protocol, path, login, pw, pw_scope, owner, allowed_users, "
                "is_private, created_by, stamp"
                ") VALUES(?, 'local', ?, '', NULL, '', ?, '', 0, ?, ?)",
                ("默认书库", str(target), username, created_by, now),
            )
            lib_id = int(cur.lastrowid)
            self.db.execute(
                "INSERT INTO library_sources(library_id, protocol, path, login, pw, pw_scope, stamp) "
                "VALUES(?, 'local', ?, '', NULL, '', ?)",
                (lib_id, str(target), now),
            )
        row = self.db.execute(
            "SELECT * FROM libraries WHERE id = ?", (lib_id,)
        ).fetchone()
        user_row = {"name": username, "admin": 0}
        return self._format_library(row, user_row)

    async def handle_list(self, request: web.Request) -> web.Response:
        scope = request.query.get("scope", "").strip().lower()
        if scope == "admin":
            if not request["u"]["admin"]:
                return fail("需要管理员权限。", 403)
            return web.json_response(
                {"libraries": self.list_for_admin(request["u"], request["a"])}
            )
        return web.json_response(
            {"libraries": self.list_for_session(request["u"], request["a"])}
        )

    async def handle_create(self, request: web.Request) -> web.Response:
        try:
            payload = await request.json()
            if not isinstance(payload, dict):
                raise ValueError("请求体必须是有效的 JSON 对象。")
            created = self.create_library(request["u"], request["a"], payload)
        except PermissionError as exc:
            return fail(str(exc), 403)
        except ValueError as exc:
            return fail(str(exc), 400)
        except OSError:
            return fail("创建目录失败，请检查挂载目录写入权限。", 422)

        if not created["is_private"]:
            self.db.add_audit(
                request["u"]["name"],
                request.get("client_ip", ""),
                "library_created",
                created["name"],
            )
        return web.json_response(
            {
                "library": created,
                "libraries": self.list_for_session(request["u"], request["a"]),
            }
        )

    async def handle_add_source(self, request: web.Request) -> web.Response:
        try:
            payload = await request.json()
            if not isinstance(payload, dict):
                raise ValueError("请求体必须是有效的 JSON 对象。")
            raw_lib_id = request.match_info["id"]
            updated = self.add_source(request["u"], request["a"], raw_lib_id, payload)
        except PermissionError as exc:
            return fail(str(exc), 403)
        except ValueError as exc:
            return fail(str(exc), 400)
        except OSError:
            return fail("添加存储源失败。", 422)
        return web.json_response(
            {
                "library": updated,
                "libraries": self.list_for_session(request["u"], request["a"]),
            }
        )

    async def handle_delete_source(self, request: web.Request) -> web.Response:
        try:
            payload = await request.json()
            if not isinstance(payload, dict):
                raise ValueError("请求体必须是有效的 JSON 对象。")
            lib_id = int(str(request.match_info["id"]).strip())
            raw_src = payload.get("source_id")
            if isinstance(raw_src, bool):
                raise ValueError("无效的存储源编号。")
            source_id = int(str(raw_src).strip())
            updated = self.delete_source(request["u"], request["a"], lib_id, source_id)
        except PermissionError as exc:
            return fail(str(exc), 403)
        except ValueError as exc:
            return fail(str(exc), 400)
        return web.json_response(
            {
                "library": updated,
                "libraries": self.list_for_session(request["u"], request["a"]),
            }
        )

    async def handle_mkdir_source(self, request: web.Request) -> web.Response:
        try:
            payload = await request.json()
            if not isinstance(payload, dict):
                raise ValueError("请求体必须是有效的 JSON 对象。")
            raw_lib_id = request.match_info["id"]
            raw_src = str(payload.get("source_id", "")).strip()
            updated = self.mkdir_source(request["u"], request["a"], raw_lib_id, raw_src)
        except PermissionError as exc:
            return fail(str(exc), 403)
        except ValueError as exc:
            return fail(str(exc), 400)
        except OSError:
            return fail("创建目录失败，请检查挂载目录写入权限。", 422)
        return web.json_response(
            {
                "library": updated,
                "libraries": self.list_for_session(request["u"], request["a"]),
            }
        )

    async def handle_delete(self, request: web.Request) -> web.Response:
        try:
            payload = await request.json()
            if not isinstance(payload, dict):
                raise ValueError("请求体必须是有效的 JSON 对象。")
            raw_id = payload.get("id")
            if isinstance(raw_id, bool):
                raise ValueError("无效的书库编号。")
            lib_id = int(str(raw_id).strip())
            self.delete_library(request["u"], request["a"], lib_id)
        except PermissionError as exc:
            return fail(str(exc), 403)
        except ValueError as exc:
            return fail(str(exc), 400)
        return web.json_response(
            {"libraries": self.list_for_session(request["u"], request["a"])}
        )
