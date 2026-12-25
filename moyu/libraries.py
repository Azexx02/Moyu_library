"""Unified saved library sources (Local / SMB / WebDAV) with private isolation."""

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


def effective_user_local_roots(
    user_row: Any, config: Config, db: Database
) -> tuple[tuple[Path, ...], tuple[tuple[str, Path], ...]]:
    """Combine env/override local roots with admin-assigned local normal libraries."""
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
        "SELECT name, path FROM libraries "
        "WHERE protocol = 'local' AND owner = ? AND is_private = 0 "
        "ORDER BY id ASC",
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
    if user_row["admin"]:
        return True
    raw = str(row["allowed_users"] or "").strip()
    if raw in ("", "*"):
        return True
    return user_row["name"] in _parse_allowed_users(raw)


def _format_row(row: Any, user_row: Any) -> dict[str, Any]:
    owner = row["owner"] or ""
    created_by = row["created_by"] or ""
    is_private = bool(row["is_private"])
    proto = row["protocol"]
    path_str = row["path"]
    exists = True
    if proto == "local":
        try:
            p = Path(path_str)
            exists = p.exists() and p.is_dir()
        except OSError:
            exists = False

    if not owner:
        managed = "shared"
    elif created_by and created_by != owner:
        managed = "admin"
    else:
        managed = "personal"

    can_delete = bool(
        (is_private and owner == user_row["name"])
        or (
            not is_private
            and (user_row["admin"] or (owner == user_row["name"] and created_by == owner))
        )
    )
    return {
        "id": str(row["id"]),
        "name": row["name"],
        "protocol": proto,
        "path": path_str,
        "login": row["login"] or "",
        "has_pw": row["pw"] is not None,
        "owner": owner,
        "allowed_users": row["allowed_users"] or "",
        "is_private": is_private,
        "managed": managed,
        "exists": exists,
        "can_delete": can_delete,
    }


class LibrarySourceService:
    """Manages unified saved library sources across Local, SMB, and WebDAV."""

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

    def list_for_session(self, user_row: Any, session: dict[str, Any]) -> list[dict[str, Any]]:
        """List libraries visible to *session*, hiding private libraries unless private_mode."""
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
            item = _format_row(row, user_row)
            items.append(item)
            if item["protocol"] == "local":
                covered_local.add(_norm_key(item["path"]))

        # Never leak a user's private local library path back out via env:<idx> in normal mode
        if not private_mode:
            priv_local_rows = self.db.execute(
                "SELECT path FROM libraries "
                "WHERE owner = ? AND is_private = 1 AND protocol = 'local'",
                (username,),
            ).fetchall()
            for prow in priv_local_rows:
                covered_local.add(_norm_key(prow["path"]))

        # Append env / per-user root shortcuts not already represented by a DB row
        _env_roots, env_labels = resolve_user_local_roots(user_row, self.config)
        if (
            user_row["admin"]
            and len(env_labels) == 1
            and env_labels[0][0] == str(env_labels[0][1])
        ):
            if username == "admin":
                admin_home = env_labels[0][1] / "admin"
                if _norm_key(str(admin_home)) not in covered_local:
                    try:
                        exists = admin_home.exists() and admin_home.is_dir()
                    except OSError:
                        exists = False
                    items.append(
                        {
                            "id": "env:admin-home",
                            "name": "我的书库",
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
                        }
                    )
            return items

        for idx, (label, path_obj) in enumerate(env_labels):
            p_str = str(path_obj)
            if _norm_key(p_str) in covered_local:
                continue
            try:
                exists = path_obj.exists() and path_obj.is_dir()
            except OSError:
                exists = False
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
                }
            )
        return items

    def list_connectable_for_virtual(
        self,
        user_row: Any,
        session: dict[str, Any],
        only_private: bool = False,
        include_normal_for_private_items: bool = False,
    ) -> list[dict[str, Any]]:
        """Return resolved, ready-to-connect libraries for virtual aggregated views."""
        entries = self.list_for_session(user_row, session)
        resolved: list[dict[str, Any]] = []
        for entry in entries:
            if entry["protocol"] == "local" and entry.get("exists") is False:
                continue
            if only_private and not entry["is_private"] and not include_normal_for_private_items:
                continue
            try:
                resolved.append(self.resolve_for_connect(user_row, session, entry["id"]))
            except ValueError:
                continue
        return resolved

    def list_for_admin(self, user_row: Any, session: dict[str, Any]) -> list[dict[str, Any]]:
        """Return libraries manageable by admin. Never leaks other users' private libraries."""
        private_mode = bool(session.get("private_mode"))
        rows = self.db.execute(
            "SELECT * FROM libraries "
            "WHERE is_private = 0 OR (owner = ? AND is_private = 1 AND ? = 1) "
            "ORDER BY is_private ASC, CASE WHEN owner = '' THEN 0 ELSE 1 END ASC, id ASC",
            (user_row["name"], int(private_mode)),
        ).fetchall()
        return [_format_row(row, user_row) for row in rows]

    def resolve_for_connect(
        self, user_row: Any, session: dict[str, Any], library_id: str
    ) -> dict[str, Any]:
        """Resolve and authorize a library ID for ``POST /connect``."""
        cleaned_id = str(library_id or "").strip()
        if cleaned_id == "env:admin-home":
            username = str(user_row["name"] or "").strip()
            if not user_row["admin"] or username != "admin":
                raise ValueError("书库不存在或无访问权限。")
            _env_roots, env_labels = resolve_user_local_roots(user_row, self.config)
            if len(env_labels) != 1 or env_labels[0][0] != str(env_labels[0][1]):
                raise ValueError("书库不存在或无访问权限。")
            admin_home = env_labels[0][1] / "admin"
            return {
                "id": cleaned_id,
                "name": "我的书库",
                "protocol": "local",
                "path": str(admin_home),
                "login": "",
                "pw": "",
                "is_private": False,
                "allow_assigned_local": True,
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
            return {
                "id": cleaned_id,
                "name": label,
                "protocol": "local",
                "path": str(path_obj),
                "login": "",
                "pw": "",
                "is_private": False,
                "allow_assigned_local": True,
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

        return {
            "id": str(row["id"]),
            "name": row["name"],
            "protocol": row["protocol"],
            "path": row["path"],
            "login": row["login"] or "",
            "pw": self._decrypt_pw(row, session),
            "is_private": is_private,
            "allow_assigned_local": row["protocol"] == "local",
        }

    def create_library(
        self, user_row: Any, session: dict[str, Any], payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Validate and create a library source row."""
        name = str(payload.get("name", "")).strip()
        if not 1 <= len(name) <= 40 or "\x00" in name:
            raise ValueError("书库名称需为 1 至 40 个字符。")

        proto = str(payload.get("protocol", "local")).strip().lower()
        if proto not in _VALID_PROTOCOLS:
            raise ValueError("不支持的存储协议。")

        raw_path = str(payload.get("path", "")).strip()
        if not raw_path or len(raw_path) > 500 or "\x00" in raw_path:
            raise ValueError("请填写有效的书库路径或地址。")

        is_private = bool(payload.get("is_private"))
        is_admin = bool(user_row["admin"])
        username = user_row["name"]

        if is_private and not session.get("private_mode"):
            raise PermissionError("无权创建私密书库。")

        if is_private or not is_admin:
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
                if payload.get("create_dir"):
                    path_obj.mkdir(parents=True, exist_ok=True)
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
                if priv_key is None:
                    raise PermissionError("当前会话无法加密私密书库凭据。")
                pw_blob = priv_key.encrypt(raw_pw.encode("utf-8"))
                pw_scope = "private"
            elif owner == "" or (is_admin and owner != username):
                pw_blob = self.shared_key.encrypt(raw_pw.encode("utf-8"))
                pw_scope = "shared"
            else:
                norm_key: Fernet | None = session.get("key")
                if norm_key is None:
                    raise ValueError("当前会话无法加密普通书库凭据。")
                pw_blob = norm_key.encrypt(raw_pw.encode("utf-8"))
                pw_scope = "normal"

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
                time.time(),
            ),
        )
        self.db.commit()
        row = self.db.execute(
            "SELECT * FROM libraries WHERE id = ?", (cur.lastrowid,)
        ).fetchone()
        return _format_row(row, user_row)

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
        elif not user_row["admin"] and not (
            owner == user_row["name"] and created_by == user_row["name"]
        ):
            raise PermissionError("无权删除该书库。")
        self.db.execute("DELETE FROM libraries WHERE id = ?", (lib_id,))
        self.db.commit()

    def create_default_home_for_user(
        self, username: str, custom_path: str | None = None
    ) -> dict[str, Any] | None:
        """Create and bind a default local ``我的书库`` directory for a new user."""
        if not self.config.local_roots:
            return None
        if not _SAFE_USER_RE.match(username) or username in (".", ".."):
            return None
        if custom_path and custom_path.strip():
            target = validate_library_local_path(
                custom_path.strip(), self.config.local_roots, allow_missing=True
            )
        else:
            target = (self.config.local_roots[0] / username).resolve()
            root = self.config.local_roots[0].resolve()
            if not target.is_relative_to(root):
                return None
        try:
            target.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        cur = self.db.execute(
            "INSERT INTO libraries("
            "name, protocol, path, login, pw, pw_scope, owner, allowed_users, "
            "is_private, created_by, stamp"
            ") VALUES(?, 'local', ?, '', NULL, '', ?, '', 0, 'admin', ?)",
            ("我的书库", str(target), username, time.time()),
        )
        self.db.commit()
        row = self.db.execute(
            "SELECT * FROM libraries WHERE id = ?", (cur.lastrowid,)
        ).fetchone()
        user_row = {"name": username, "admin": 0}
        return _format_row(row, user_row)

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
