"""User authentication, session management, and encrypted NAS history."""

from __future__ import annotations

import asyncio
import base64
import collections
import hashlib
import hmac
import os
import re
import secrets
import time
from typing import Any

from aiohttp import web
from cryptography.fernet import Fernet

from moyu.config import Config
from moyu.db import Database
from moyu.storage import resolve_user_local_roots

SCRYPT_N = 32768
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 64
SCRYPT_MAXMEM = 67108864

COOKIE_NAME = "moyu2"
SESSION_SHORT_SEC = 43200
SESSION_LONG_SEC = 2592000
LOGIN_WINDOW_SEC = 120
MAX_LOGIN_ATTEMPTS = 10

_TOGGLE_SQL = {
    "active": "UPDATE users SET active = 1 - active WHERE name = ?",
    "editor": "UPDATE users SET editor = 1 - editor WHERE name = ?",
    "admin": "UPDATE users SET admin = 1 - admin WHERE name = ?",
}


def fail(message: str, status: int = 400) -> web.Response:
    """Return a JSON error response."""
    return web.json_response({"error": message}, status=status)


def derive_credentials(password: str, salt: bytes) -> tuple[bytes, Fernet]:
    """Derive password verifier and Fernet key from password and salt."""
    data = hashlib.scrypt(
        password.encode(),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_DKLEN,
        maxmem=SCRYPT_MAXMEM,
    )
    return data[:32], Fernet(base64.urlsafe_b64encode(data[32:]))


async def _parse_json(request: web.Request) -> dict[str, Any]:
    try:
        data = await request.json()
    except Exception as exc:
        raise ValueError("请求体必须是有效的 JSON。") from exc
    if not isinstance(data, dict):
        raise ValueError("请求体必须是 JSON 对象。")
    return data


class AccountService:
    """Manages site accounts, sessions, password changes, and NAS credential history."""

    def __init__(self, db: Database, config: Config) -> None:
        self.db = db
        self.config = config
        self.logins: dict[str, dict[str, Any]] = {}
        self.auth_limit = asyncio.Semaphore(2)
        self.tries: dict[str, list[float]] = collections.defaultdict(list)

    def create_user(
        self,
        name: str,
        password: str,
        admin: bool = False,
        editor: bool = False,
        local_roots: str = "",
    ) -> None:
        salt = os.urandom(16)
        verifier, _ = derive_credentials(password, salt)
        self.db.execute(
            "INSERT INTO users(name, salt, verifier, admin, editor, active, local_roots) "
            "VALUES(?, ?, ?, ?, ?, 1, ?)",
            (name, salt, verifier, int(admin), int(editor), local_roots.strip()[:500]),
        )
        self.db.commit()

    def get_user(self, name: str) -> Any:
        return self.db.execute("SELECT * FROM users WHERE name = ?", (name,)).fetchone()

    def bootstrap_admin(self, password_env: str | None = None) -> bool:
        """Create the initial admin account from env var or bootstrap file if absent.

        Returns True if a new admin user was created.
        """
        if self.get_user("admin"):
            return False

        pw = password_env.strip() if password_env else ""
        bootstrap_file = self.config.state_dir / "bootstrap"

        if not pw and bootstrap_file.exists():
            pw = bootstrap_file.read_text(encoding="utf-8").strip()
            if not 10 <= len(pw) <= 256:
                raise ValueError("bootstrap 密码长度需为 10 至 256 个字符。")
            self.create_user("admin", pw, admin=True, editor=True)
            bootstrap_file.unlink()
            return True

        if pw:
            if not 10 <= len(pw) <= 256:
                raise ValueError("MOYU_ADMIN_PASSWORD 长度需为 10 至 256 个字符。")
            self.create_user("admin", pw, admin=True, editor=True)
            return True

        return False

    def list_history(self, name: str) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT rowid AS id, path, login, pw IS NOT NULL AS saved "
            "FROM history WHERE owner = ? ORDER BY stamp DESC",
            (name,),
        )
        return [dict(row) for row in rows]

    def remember_connection(
        self, session: dict[str, Any], path: str, user: str, pw: str, save: bool
    ) -> None:
        encrypted = session["key"].encrypt(pw.encode()) if save else None
        self.db.execute(
            "INSERT OR REPLACE INTO history VALUES(?, ?, ?, ?, ?)",
            (session["name"], path, user, encrypted, time.time()),
        )
        self.db.commit()

    def get_saved_password(
        self, session: dict[str, Any], path: str, user: str
    ) -> str | None:
        row = self.db.execute(
            "SELECT pw FROM history WHERE owner = ? AND path = ? AND login = ?",
            (session["name"], path, user),
        ).fetchone()
        if row and row[0]:
            return session["key"].decrypt(row[0]).decode()
        return None

    def revoke_session(self, token: str | None) -> None:
        if not token:
            return
        session = self.logins.pop(token, None)
        if session and session.get("lib"):
            lib = session["lib"]
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                lib.disconnect()
            else:
                loop.create_task(asyncio.to_thread(lib.disconnect))

    def prune_rate_limits(self, now: float | None = None) -> None:
        ts = time.time() if now is None else now
        stale = [
            ip
            for ip, stamps in self.tries.items()
            if not any(ts - stamp < LOGIN_WINDOW_SEC for stamp in stamps)
        ]
        for ip in stale:
            self.tries.pop(ip, None)

    def authenticate(self, request: web.Request) -> bool:
        token = request.cookies.get(COOKIE_NAME)
        session = self.logins.get(token) if token else None
        if not session:
            return False
        if time.time() > session["until"]:
            self.revoke_session(token)
            return False
        user = self.get_user(session["name"])
        if not user or not user["active"]:
            return False
        session["last_seen"] = time.time()
        request["a"] = session
        request["u"] = user
        return True

    def reset_password_cli(self, name: str, new_password: str) -> None:
        """Reset any user's password (including admin) from the CLI."""
        if not self.get_user(name):
            raise ValueError(f"用户不存在: {name}")
        if not 10 <= len(new_password) <= 256:
            raise ValueError("密码需为 10 至 256 个字符。")
        salt = os.urandom(16)
        verifier, _ = derive_credentials(new_password, salt)
        with self.db.conn:
            self.db.execute(
                "UPDATE users SET salt = ?, verifier = ?, active = 1 WHERE name = ?",
                (salt, verifier, name),
            )
            self.db.execute("UPDATE history SET pw = NULL WHERE owner = ?", (name,))

    def user_info_response(self, session: dict[str, Any]) -> web.Response:
        user = self.get_user(session["name"])
        eff_roots, root_pairs = resolve_user_local_roots(user, self.config)
        return web.json_response(
            {
                "name": session["name"],
                "admin": user["admin"],
                "editor": user["editor"] or user["admin"],
                "history": self.list_history(session["name"]),
                "connected": bool(session.get("lib")),
                "local_roots": [str(p) for p in eff_roots],
                "local_root_items": [
                    {"label": label, "path": str(path)} for label, path in root_pairs
                ],
            }
        )

    async def handle_signin(self, request: web.Request) -> web.Response:
        now = time.time()
        client_ip = request.get("client_ip", request.remote or "unknown")
        recent = [t for t in self.tries[client_ip] if now - t < LOGIN_WINDOW_SEC]
        self.tries[client_ip] = recent
        if len(recent) >= MAX_LOGIN_ATTEMPTS:
            return fail("尝试过于频繁，请两分钟后再试。", 429)
        recent.append(now)

        try:
            payload = await _parse_json(request)
            name = payload.get("name")
            pw = payload.get("pw")
            keep = bool(payload.get("keep"))
            if not isinstance(name, str) or not isinstance(pw, str):
                raise ValueError("请输入有效的账号和密码。")
        except ValueError as exc:
            return fail(str(exc), 400)

        if len(pw) > 256:
            return fail("密码过长。")

        user = self.get_user(name)
        salt = user["salt"] if user else bytes(16)
        async with self.auth_limit:
            value, key = await asyncio.to_thread(derive_credentials, pw, salt)

        current = self.get_user(user["name"]) if user else None
        if (
            not user
            or not user["active"]
            or not hmac.compare_digest(value, user["verifier"])
            or current is None
            or tuple(user) != tuple(current)
        ):
            self.db.add_audit(name, client_ip, "signin_failed")
            return fail("账号或密码错误，或账号已停用。", 403)

        self.tries[client_ip] = []
        self.revoke_session(request.cookies.get(COOKIE_NAME))
        token = secrets.token_urlsafe(32)
        age = SESSION_LONG_SEC if keep else SESSION_SHORT_SEC
        session: dict[str, Any] = {
            "id": secrets.token_hex(8),
            "name": user["name"],
            "key": key,
            "until": now + age,
            "ip": client_ip,
            "ua": request.headers.get("User-Agent", "")[:120],
            "created": now,
            "last_seen": now,
        }
        self.logins[token] = session
        self.db.add_audit(user["name"], client_ip, "signin_ok")

        response = self.user_info_response(session)
        response.set_cookie(
            COOKIE_NAME,
            token,
            secure=self.config.cookie_secure,
            httponly=True,
            samesite="Strict",
            max_age=age if keep else None,
        )
        return response

    async def handle_account(self, request: web.Request) -> web.Response:
        session = request["a"]
        owner = session["name"]

        if request.path == "/me":
            return self.user_info_response(session)

        if request.path == "/exit":
            self.revoke_session(request.cookies.get(COOKIE_NAME))
            response = web.json_response({})
            response.del_cookie(COOKIE_NAME)
            return response

        try:
            payload = await _parse_json(request)
        except ValueError as exc:
            return fail(str(exc), 400)

        if request.path == "/forget":
            record_id = payload.get("id")
            if isinstance(record_id, bool) or not isinstance(record_id, int):
                return fail("无效的历史记录编号。", 400)
            self.db.execute(
                "DELETE FROM history WHERE owner = ? AND rowid = ?", (owner, record_id)
            )
            self.db.commit()
            return self.user_info_response(session)

        if request.path == "/password":
            old_pw = payload.get("old")
            new_pw = payload.get("pw")
            if not isinstance(old_pw, str) or not isinstance(new_pw, str):
                return fail("请填写当前密码和新密码。", 400)
            if not 10 <= len(new_pw) <= 256:
                return fail("新密码需为 10 至 256 个字符。")
            user = self.get_user(owner)
            async with self.auth_limit:
                old_verifier, _ = await asyncio.to_thread(
                    derive_credentials, old_pw, user["salt"]
                )
            if not hmac.compare_digest(old_verifier, user["verifier"]):
                return fail("当前密码错误。")

            salt = os.urandom(16)
            async with self.auth_limit:
                verifier, new_key = await asyncio.to_thread(
                    derive_credentials, new_pw, salt
                )

            with self.db.conn:
                rows = self.db.execute(
                    "SELECT rowid, pw FROM history WHERE owner = ? AND pw IS NOT NULL",
                    (owner,),
                ).fetchall()
                for row in rows:
                    plaintext = session["key"].decrypt(row[1])
                    self.db.execute(
                        "UPDATE history SET pw = ? WHERE rowid = ?",
                        (new_key.encrypt(plaintext), row[0]),
                    )
                self.db.execute(
                    "UPDATE users SET salt = ?, verifier = ? WHERE name = ?",
                    (salt, verifier, owner),
                )

            session["key"] = new_key
            for tok, active in list(self.logins.items()):
                if active["name"] == owner and active is not session:
                    self.revoke_session(tok)
            self.db.add_audit(owner, request.get("client_ip", ""), "password_changed")
            return self.user_info_response(session)

        if not request["u"]["admin"]:
            return fail("需要管理员权限。", 403)

        action = payload.get("action")
        if action is not None and action != "":
            if not isinstance(action, str):
                return fail("无效的操作类型。", 400)
            raw_name = payload.get("name")
            if not isinstance(raw_name, str):
                return fail("请使用有效的普通账号名。", 400)
            name = raw_name.strip()
            if (
                name == owner
                or name == "admin"
                or not re.fullmatch(r"[\w.-]{1,40}", name)
            ):
                return fail("请使用有效的普通账号名。")

            if action in ("create", "reset"):
                pw = payload.get("pw")
                if not isinstance(pw, str) or not 10 <= len(pw) <= 256:
                    return fail("密码需为 10 至 256 个字符。")
            if action == "create":
                if self.get_user(name):
                    return fail("账号已存在。")
                raw_roots = str(payload.get("local_roots", "")).strip()
                if len(raw_roots) > 500 or "\x00" in raw_roots:
                    return fail("本地目录权限配置过长或无效。")
                salt = os.urandom(16)
                async with self.auth_limit:
                    verifier, _ = await asyncio.to_thread(
                        derive_credentials, payload["pw"], salt
                    )
                self.db.execute(
                    "INSERT INTO users(name, salt, verifier, admin, editor, active, local_roots) "
                    "VALUES(?, ?, ?, 0, ?, 1, ?)",
                    (name, salt, verifier, int(bool(payload.get("editor"))), raw_roots),
                )
                self.db.commit()
            elif action in ("active", "editor", "admin", "reset", "delete", "roots"):
                if not self.get_user(name):
                    return fail("用户不存在。")
                if action == "roots":
                    raw_roots = str(payload.get("local_roots", "")).strip()
                    if len(raw_roots) > 500 or "\x00" in raw_roots:
                        return fail("本地目录权限配置过长或无效。")
                    self.db.execute(
                        "UPDATE users SET local_roots = ? WHERE name = ?",
                        (raw_roots, name),
                    )
                    self.db.commit()
                elif action == "reset":
                    salt = os.urandom(16)
                    async with self.auth_limit:
                        verifier, _ = await asyncio.to_thread(
                            derive_credentials, payload["pw"], salt
                        )
                    with self.db.conn:
                        self.db.execute(
                            "UPDATE users SET salt = ?, verifier = ? WHERE name = ?",
                            (salt, verifier, name),
                        )
                        self.db.execute(
                            "UPDATE history SET pw = NULL WHERE owner = ?", (name,)
                        )
                elif action == "delete":
                    with self.db.conn:
                        for table, col in (
                            ("history", "owner"),
                            ("shelves", "owner"),
                            ("catalog", "owner"),
                            ("progress", "owner"),
                            ("bookmarks", "owner"),
                            ("users", "name"),
                        ):
                            self.db.execute(f"DELETE FROM {table} WHERE {col} = ?", (name,))
                else:
                    self.db.execute(_TOGGLE_SQL[action], (name,))
                    self.db.commit()
                for tok, active in list(self.logins.items()):
                    if active["name"] == name:
                        self.revoke_session(tok)
            else:
                return fail("未知的操作类型。", 400)
            self.db.add_audit(owner, request.get("client_ip", ""), f"admin_{action}", name)

        users = self.db.execute(
            "SELECT name, admin, editor, active, COALESCE(local_roots, '') AS local_roots "
            "FROM users ORDER BY admin DESC, name"
        )
        return web.json_response({"users": [dict(row) for row in users]})

    async def handle_sessions(self, request: web.Request) -> web.Response:
        current = request["a"]
        is_admin = bool(request["u"]["admin"])
        owner = current["name"]

        if request.method == "GET":
            items = []
            for session in self.logins.values():
                if not is_admin and session["name"] != owner:
                    continue
                items.append(
                    {
                        "id": session.get("id", ""),
                        "name": session["name"],
                        "ip": session.get("ip", ""),
                        "ua": session.get("ua", ""),
                        "created": int(session.get("created", 0) * 1000),
                        "last_seen": int(session.get("last_seen", 0) * 1000),
                        "current": session is current,
                        "connected": bool(session.get("lib")),
                    }
                )
            items.sort(key=lambda s: (not s["current"], -s["last_seen"]))
            return web.json_response({"sessions": items})

        try:
            payload = await _parse_json(request)
            if payload.get("action") != "revoke":
                raise ValueError("未知操作。")
            target_id = str(payload.get("id", "")).strip()
            if not target_id:
                raise ValueError("无效的会话编号。")
        except ValueError as exc:
            return fail(str(exc), 400)

        for tok, session in list(self.logins.items()):
            if session.get("id") != target_id:
                continue
            if not is_admin and session["name"] != owner:
                return fail("无权操作其他用户的会话。", 403)
            self.revoke_session(tok)
            self.db.add_audit(
                owner,
                request.get("client_ip", ""),
                "session_revoked",
                session["name"],
            )
            return web.json_response({"ok": True})
        return fail("会话不存在或已过期。", 404)

    async def handle_audit(self, request: web.Request) -> web.Response:
        if not request["u"]["admin"]:
            return fail("需要管理员权限。", 403)
        try:
            limit = int(request.query.get("limit", "50"))
        except ValueError:
            limit = 50
        return web.json_response({"logs": self.db.list_audit(limit)})
