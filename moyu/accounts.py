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
from cryptography.fernet import Fernet, InvalidToken

from moyu.config import Config
from moyu.db import Database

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


_USER_CACHE_TTL = 5.0


class AccountService:
    """Manages site accounts, sessions, password changes, and NAS credential history."""

    def __init__(
        self,
        db: Database,
        config: Config,
        library_sources: Any = None,
        variants: Any = None,
    ) -> None:
        self.db = db
        self.config = config
        self.library_sources = library_sources
        self.variants = variants
        self.logins: dict[str, dict[str, Any]] = {}
        self.auth_limit = asyncio.Semaphore(2)
        self.tries: dict[str, list[float]] = collections.defaultdict(list)
        self._user_cache: dict[str, tuple[float, dict[str, Any]]] = {}

    def _invalidate_user_cache(self, name: str | None = None) -> None:
        if name is None:
            self._user_cache.clear()
        else:
            self._user_cache.pop(name, None)

    def _get_user_cached(self, name: str) -> dict[str, Any] | None:
        now = time.monotonic()
        entry = self._user_cache.get(name)
        if entry is not None and (now - entry[0]) < _USER_CACHE_TTL:
            return entry[1]
        row = self.db.execute("SELECT * FROM users WHERE name = ?", (name,)).fetchone()
        if not row:
            self._user_cache.pop(name, None)
            return None
        user_dict = dict(row)
        self._user_cache[name] = (now, user_dict)
        return user_dict

    def _ensure_normal_dek(self, user_row: Any, pw_key: Fernet) -> tuple[bytes, Fernet]:
        wrapped = user_row["normal_key_by_pw"]
        if wrapped:
            try:
                dek = pw_key.decrypt(wrapped)
                return dek, Fernet(dek)
            except InvalidToken:
                pass
        dek = Fernet.generate_key()
        dek_fernet = Fernet(dek)
        owner = user_row["name"]
        with self.db.conn:
            hist_rows = self.db.execute(
                "SELECT rowid, pw FROM history WHERE owner = ? AND is_private = 0 AND pw IS NOT NULL",
                (owner,),
            ).fetchall()
            for r in hist_rows:
                try:
                    pt = pw_key.decrypt(r["pw"])
                    self.db.execute(
                        "UPDATE history SET pw = ? WHERE rowid = ?",
                        (dek_fernet.encrypt(pt), r["rowid"]),
                    )
                except InvalidToken:
                    self.db.execute(
                        "UPDATE history SET pw = NULL WHERE rowid = ?",
                        (r["rowid"],),
                    )
            lib_rows = self.db.execute(
                "SELECT id, pw FROM libraries "
                "WHERE owner = ? AND is_private = 0 AND pw_scope = 'normal' AND pw IS NOT NULL",
                (owner,),
            ).fetchall()
            for r in lib_rows:
                try:
                    pt = pw_key.decrypt(r["pw"])
                    self.db.execute(
                        "UPDATE libraries SET pw = ? WHERE id = ?",
                        (dek_fernet.encrypt(pt), r["id"]),
                    )
                except InvalidToken:
                    self.db.execute(
                        "UPDATE libraries SET pw = NULL WHERE id = ?",
                        (r["id"],),
                    )
            self.db.execute(
                "UPDATE users SET normal_key_by_pw = ? WHERE name = ?",
                (pw_key.encrypt(dek), owner),
            )
        return dek, dek_fernet

    def create_user(
        self,
        name: str,
        password: str,
        admin: bool = False,
        editor: bool = False,
        local_roots: str = "",
    ) -> None:
        salt = os.urandom(16)
        verifier, pw_key = derive_credentials(password, salt)
        dek = Fernet.generate_key()
        self.db.execute(
            "INSERT INTO users("
            "name, salt, verifier, admin, editor, active, local_roots, normal_key_by_pw"
            ") VALUES(?, ?, ?, ?, ?, 1, ?, ?)",
            (
                name,
                salt,
                verifier,
                int(admin),
                int(editor),
                local_roots.strip()[:500],
                pw_key.encrypt(dek),
            ),
        )
        self.db.commit()
        self._invalidate_user_cache(name)

    def has_any_admin(self) -> bool:
        row = self.db.execute("SELECT 1 FROM users WHERE admin = 1 LIMIT 1").fetchone()
        return row is not None

    def count_active_admins(self) -> int:
        row = self.db.execute(
            "SELECT COUNT(*) FROM users WHERE admin = 1 AND active = 1"
        ).fetchone()
        return int(row[0]) if row else 0

    def get_user(self, name: str) -> Any:
        return self.db.execute("SELECT * FROM users WHERE name = ?", (name,)).fetchone()

    def bootstrap_admin(self, password_env: str | None = None) -> bool:
        """Create the initial admin account from env var or bootstrap file if absent.

        Returns True if a new admin user was created.
        """
        if self.has_any_admin():
            return False

        pw = password_env.strip() if password_env else ""
        bootstrap_file = self.config.state_dir / "bootstrap"

        if not pw and bootstrap_file.exists():
            pw = bootstrap_file.read_text(encoding="utf-8").strip()
            if not 1 <= len(pw) <= 256:
                raise ValueError("bootstrap 密码需为 1 至 256 个字符。")
            self.create_user("admin", pw, admin=True, editor=True)
            bootstrap_file.unlink()
            return True

        if pw:
            if len(pw) > 256:
                raise ValueError("MOYU_ADMIN_PASSWORD 需为 1 至 256 个字符。")
            self.create_user("admin", pw, admin=True, editor=True)
            return True

        return False

    def list_history(
        self, name: str, include_private: bool = False
    ) -> list[dict[str, Any]]:
        if include_private:
            rows = self.db.execute(
                "SELECT rowid AS id, path, login, pw IS NOT NULL AS saved, "
                "COALESCE(is_private, 0) AS is_private "
                "FROM history WHERE owner = ? ORDER BY stamp DESC",
                (name,),
            )
        else:
            rows = self.db.execute(
                "SELECT rowid AS id, path, login, pw IS NOT NULL AS saved, "
                "COALESCE(is_private, 0) AS is_private "
                "FROM history WHERE owner = ? AND COALESCE(is_private, 0) = 0 "
                "ORDER BY stamp DESC",
                (name,),
            )
        return [dict(row) for row in rows]

    def remember_connection(
        self,
        session: dict[str, Any],
        path: str,
        user: str,
        pw: str,
        save: bool,
        is_private: bool = False,
    ) -> None:
        use_private = bool(is_private and session.get("private_mode"))
        cipher = session.get("private_key") if use_private else session.get("key")
        encrypted = cipher.encrypt(pw.encode()) if (save and cipher is not None) else None
        self.db.execute(
            "INSERT OR REPLACE INTO history(owner, path, login, pw, stamp, is_private) "
            "VALUES(?, ?, ?, ?, ?, ?)",
            (session["name"], path, user, encrypted, time.time(), int(use_private)),
        )
        self.db.commit()

    def get_saved_password(
        self, session: dict[str, Any], path: str, user: str
    ) -> str | None:
        row = self.db.execute(
            "SELECT pw, COALESCE(is_private, 0) AS is_private FROM history "
            "WHERE owner = ? AND path = ? AND login = ?",
            (session["name"], path, user),
        ).fetchone()
        if not row or not row[0]:
            return None
        if row["is_private"]:
            if not session.get("private_mode"):
                return None
            cipher = session.get("private_key")
        else:
            cipher = session.get("key")
        if cipher is None:
            return None
        try:
            return cipher.decrypt(row[0]).decode()
        except (InvalidToken, UnicodeDecodeError):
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
        user = self._get_user_cached(session["name"])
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
        if not 1 <= len(new_password) <= 256:
            raise ValueError("密码需为 1 至 256 个字符。")
        salt = os.urandom(16)
        verifier, pw_key = derive_credentials(new_password, salt)
        dek = Fernet.generate_key()
        with self.db.conn:
            self.db.execute(
                "UPDATE users SET salt = ?, verifier = ?, active = 1, "
                "normal_key_by_pw = ?, normal_key_by_priv = NULL WHERE name = ?",
                (salt, verifier, pw_key.encrypt(dek), name),
            )
            self.db.execute(
                "UPDATE history SET pw = NULL WHERE owner = ? AND COALESCE(is_private, 0) = 0",
                (name,),
            )
            self.db.execute(
                "UPDATE libraries SET pw = NULL "
                "WHERE owner = ? AND COALESCE(is_private, 0) = 0 AND pw_scope = 'normal'",
                (name,),
            )
        self._invalidate_user_cache(name)

    def rename_user(
        self,
        old_name: str,
        new_name: str,
        acting_session: dict[str, Any] | None = None,
    ) -> None:
        """Atomically rename *old_name* to *new_name* across DB tables, variants, and sessions."""
        old_clean = str(old_name or "").strip()
        new_clean = str(new_name or "").strip()
        if not re.fullmatch(r"[\w.-]{1,40}", new_clean) or new_clean in (".", ".."):
            raise ValueError("新用户名需为 1–40 位字母、数字、下划线、点或连字符。")
        if old_clean == new_clean:
            raise ValueError("新用户名与当前用户名相同。")
        if not self.get_user(old_clean):
            raise ValueError("原用户不存在。")
        if self.get_user(new_clean):
            raise ValueError("目标用户名已存在。")
        if self.variants is not None and self.variants.has_active_jobs_for_user(old_clean):
            raise ValueError("该用户有正在进行的后台翻译/嵌字任务，请先暂停后再修改用户名。")

        old_scope = f"user:{old_clean}"
        new_scope = f"user:{new_clean}"
        with self.db._lock, self.db.conn:
            self.db.conn.execute(
                "UPDATE users SET name = ? WHERE name = ?", (new_clean, old_clean)
            )
            for table, col in (
                ("history", "owner"),
                ("shelves", "owner"),
                ("catalog", "owner"),
                ("bookmarks", "owner"),
                ("progress", "owner"),
                ("private_items", "owner"),
                ("libraries", "owner"),
                ("libraries", "created_by"),
            ):
                self.db.conn.execute(
                    f"UPDATE {table} SET {col} = ? WHERE {col} = ?",
                    (new_clean, old_clean),
                )
            lib_rows = self.db.conn.execute(
                "SELECT id, allowed_users FROM libraries "
                "WHERE allowed_users IS NOT NULL AND allowed_users != '' AND allowed_users != '*'"
            ).fetchall()
            for r in lib_rows:
                tokens = [t.strip() for t in str(r["allowed_users"]).split(",") if t.strip()]
                if old_clean in tokens:
                    updated_tokens: list[str] = []
                    for tok in tokens:
                        mapped = new_clean if tok == old_clean else tok
                        if mapped not in updated_tokens:
                            updated_tokens.append(mapped)
                    self.db.conn.execute(
                        "UPDATE libraries SET allowed_users = ? WHERE id = ?",
                        (",".join(updated_tokens), r["id"]),
                    )
            self.db.conn.execute(
                "UPDATE book_variants SET scope = ? WHERE scope = ?",
                (new_scope, old_scope),
            )
            row_pa = self.db.conn.execute(
                "SELECT value FROM settings WHERE key = 'primary_admin'"
            ).fetchone()
            current_pa = row_pa[0] if row_pa and row_pa[0] else "admin"
            if current_pa == old_clean:
                self.db.conn.execute(
                    "INSERT OR REPLACE INTO settings(key, value) VALUES('primary_admin', ?)",
                    (new_clean,),
                )

        if self.variants is not None:
            self.variants.rename_user_scope(old_clean, new_clean)

        self._invalidate_user_cache(old_clean)
        self._invalidate_user_cache(new_clean)
        for tok, active in list(self.logins.items()):
            if active["name"] != old_clean:
                continue
            if acting_session is not None and active is acting_session:
                active["name"] = new_clean
            else:
                self.revoke_session(tok)

    def user_info_response(self, session: dict[str, Any]) -> web.Response:
        from moyu.libraries import effective_user_local_roots

        user = self.get_user(session["name"])
        private_mode = bool(session.get("private_mode"))
        eff_roots, root_pairs = effective_user_local_roots(user, self.config, self.db)
        libraries = (
            self.library_sources.list_for_session(user, session)
            if self.library_sources is not None
            else []
        )
        return web.json_response(
            {
                "name": session["name"],
                "admin": user["admin"],
                "editor": user["editor"] or user["admin"],
                "history": self.list_history(session["name"], include_private=private_mode),
                "connected": bool(session.get("lib")),
                "private_mode": private_mode,
                "lib_private": bool(private_mode and session.get("lib_private")),
                "library_id": session.get("library_id"),
                "libraries": libraries,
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

        if not pw or len(pw) > 256:
            return fail("密码不能为空且不超过 256 个字符。")

        user = self.get_user(name)
        salt = user["salt"] if user else bytes(16)
        async with self.auth_limit:
            value, pw_key = await asyncio.to_thread(derive_credentials, pw, salt)

        normal_ok = bool(user) and hmac.compare_digest(value, user["verifier"])
        private_ok = False
        priv_key_derived: Fernet | None = None
        if (
            user
            and not normal_ok
            and user["private_salt"]
            and user["private_verifier"]
        ):
            async with self.auth_limit:
                priv_val, priv_key_derived = await asyncio.to_thread(
                    derive_credentials, pw, user["private_salt"]
                )
            private_ok = hmac.compare_digest(priv_val, user["private_verifier"])

        current = self.get_user(user["name"]) if user else None
        if (
            not user
            or not user["active"]
            or (not normal_ok and not private_ok)
            or current is None
            or tuple(user) != tuple(current)
        ):
            self.db.add_audit(name, client_ip, "signin_failed")
            return fail("账号或密码错误，或账号已停用。", 403)

        session_dek: bytes | None = None
        if private_ok and priv_key_derived is not None:
            private_mode = True
            private_key: Fernet | None = priv_key_derived
            session_key: Fernet | None = None
            if user["normal_key_by_priv"]:
                try:
                    dek = priv_key_derived.decrypt(user["normal_key_by_priv"])
                    session_dek = dek
                    session_key = Fernet(dek)
                except InvalidToken:
                    session_key = None
        else:
            private_mode = False
            private_key = None
            session_dek, session_key = await asyncio.to_thread(
                self._ensure_normal_dek, user, pw_key
            )

        self.tries[client_ip] = []
        self.revoke_session(request.cookies.get(COOKIE_NAME))
        token = secrets.token_urlsafe(32)
        age = SESSION_LONG_SEC if keep else SESSION_SHORT_SEC
        session: dict[str, Any] = {
            "id": secrets.token_hex(8),
            "name": user["name"],
            "dek": session_dek,
            "key": session_key,
            "private_key": private_key,
            "private_mode": private_mode,
            "lib_private": False,
            "library_id": None,
            "until": now + age,
            "ip": client_ip,
            "ua": request.headers.get("User-Agent", "")[:120],
            "created": now,
            "last_seen": now,
        }
        self.logins[token] = session
        self.db.add_audit(user["name"], client_ip, "signin_ok")

        if self.config.cookie_secure_mode == "true":
            use_secure_cookie = True
        elif self.config.cookie_secure_mode == "false":
            use_secure_cookie = False
        else:
            use_secure_cookie = bool(
                self.config.tls_enabled
                or request.get("is_https")
                or (
                    request.get("trusted_proxy")
                    and request.headers.get("Origin", "").startswith("https://")
                )
            )
        response = self.user_info_response(session)
        response.set_cookie(
            COOKIE_NAME,
            token,
            secure=use_secure_cookie,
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
            if not 1 <= len(new_pw) <= 256:
                return fail("新密码需为 1 至 256 个字符。")
            user = self.get_user(owner)
            async with self.auth_limit:
                old_verifier, old_pw_key = await asyncio.to_thread(
                    derive_credentials, old_pw, user["salt"]
                )
            if not hmac.compare_digest(old_verifier, user["verifier"]):
                return fail("当前密码错误。")

            if user["private_salt"] and user["private_verifier"]:
                async with self.auth_limit:
                    chk_priv, _ = await asyncio.to_thread(
                        derive_credentials, new_pw, user["private_salt"]
                    )
                if hmac.compare_digest(chk_priv, user["private_verifier"]):
                    return fail("普通密码不能与独立空间密码相同。")

            dek, dek_fernet = await asyncio.to_thread(
                self._ensure_normal_dek, user, old_pw_key
            )
            salt = os.urandom(16)
            async with self.auth_limit:
                verifier, new_pw_key = await asyncio.to_thread(
                    derive_credentials, new_pw, salt
                )

            with self.db.conn:
                self.db.execute(
                    "UPDATE users SET salt = ?, verifier = ?, normal_key_by_pw = ? "
                    "WHERE name = ?",
                    (salt, verifier, new_pw_key.encrypt(dek), owner),
                )
            self._invalidate_user_cache(owner)

            session["dek"] = dek
            session["key"] = dek_fernet
            for tok, active in list(self.logins.items()):
                if active["name"] == owner and active is not session:
                    self.revoke_session(tok)
            self.db.add_audit(owner, request.get("client_ip", ""), "password_changed")
            return self.user_info_response(session)

        if not request["u"]["admin"]:
            return fail("需要管理员权限。", 403)

        renamed_info: dict[str, str] | None = None
        action = payload.get("action")
        if action is not None and action != "":
            if not isinstance(action, str):
                return fail("无效的操作类型。", 400)
            raw_name = payload.get("name")
            if not isinstance(raw_name, str):
                return fail("请使用有效的账号名。", 400)
            name = raw_name.strip()
            if not re.fullmatch(r"[\w.-]{1,40}", name) or name in (".", ".."):
                return fail("请使用有效的账号名。")

            if action == "rename":
                raw_new = payload.get("new_name")
                if not isinstance(raw_new, str):
                    return fail("请输入有效的新用户名。", 400)
                new_name = raw_new.strip()
                try:
                    self.rename_user(name, new_name, acting_session=session)
                except ValueError as exc:
                    return fail(str(exc), 400)
                owner = session["name"]
                renamed_info = {"old": name, "new": new_name}
                self.db.add_audit(
                    owner,
                    request.get("client_ip", ""),
                    "admin_rename",
                    f"{name} -> {new_name}",
                )
            elif action == "create":
                pw = payload.get("pw")
                if not isinstance(pw, str) or not 1 <= len(pw) <= 256:
                    return fail("密码需为 1 至 256 个字符。")
                if self.get_user(name):
                    return fail("账号已存在。")
                raw_roots = str(payload.get("local_roots", "")).strip()
                if len(raw_roots) > 500 or "\x00" in raw_roots:
                    return fail("本地目录权限配置过长或无效。")
                raw_home_path = str(payload.get("home_path", "")).strip()
                if raw_home_path:
                    from moyu.libraries import validate_library_local_path

                    try:
                        validate_library_local_path(
                            raw_home_path,
                            self.config.local_roots,
                            allow_missing=True,
                        )
                    except ValueError as exc:
                        return fail(str(exc), 400)
                salt = os.urandom(16)
                async with self.auth_limit:
                    verifier, pw_key = await asyncio.to_thread(
                        derive_credentials, payload["pw"], salt
                    )
                self.db.execute(
                    "INSERT INTO users("
                    "name, salt, verifier, admin, editor, active, local_roots, normal_key_by_pw"
                    ") VALUES(?, ?, ?, 0, ?, 1, ?, ?)",
                    (
                        name,
                        salt,
                        verifier,
                        int(bool(payload.get("editor"))),
                        raw_roots,
                        pw_key.encrypt(Fernet.generate_key()),
                    ),
                )
                self.db.commit()
                self._invalidate_user_cache(name)
                if raw_home_path and self.library_sources is not None:
                    self.library_sources.create_default_home_for_user(
                        name, custom_path=raw_home_path, created_by=owner
                    )
                elif payload.get("auto_home") and self.library_sources is not None:
                    self.library_sources.create_default_home_for_user(
                        name, created_by=owner
                    )
                self.db.add_audit(owner, request.get("client_ip", ""), "admin_create", name)
            elif action == "reset":
                target = self.get_user(name)
                if not target:
                    return fail("用户不存在。")
                pw = payload.get("pw")
                if not isinstance(pw, str) or not 1 <= len(pw) <= 256:
                    return fail("密码需为 1 至 256 个字符。")
                if target["private_salt"] and target["private_verifier"]:
                    async with self.auth_limit:
                        chk_priv, _ = await asyncio.to_thread(
                            derive_credentials, pw, target["private_salt"]
                        )
                    if hmac.compare_digest(chk_priv, target["private_verifier"]):
                        return fail("普通密码不能与独立空间密码相同。")
                salt = os.urandom(16)
                async with self.auth_limit:
                    verifier, pw_key = await asyncio.to_thread(
                        derive_credentials, pw, salt
                    )
                if name == owner and isinstance(session.get("dek"), (bytes, bytearray)):
                    existing_dek = bytes(session["dek"])
                    with self.db.conn:
                        self.db.execute(
                            "UPDATE users SET salt = ?, verifier = ?, normal_key_by_pw = ? "
                            "WHERE name = ?",
                            (salt, verifier, pw_key.encrypt(existing_dek), name),
                        )
                    session["key"] = Fernet(existing_dek)
                    self._invalidate_user_cache(name)
                    for tok, active in list(self.logins.items()):
                        if active["name"] == name and active is not session:
                            self.revoke_session(tok)
                else:
                    dek = Fernet.generate_key()
                    with self.db.conn:
                        self.db.execute(
                            "UPDATE users SET salt = ?, verifier = ?, "
                            "normal_key_by_pw = ?, normal_key_by_priv = NULL WHERE name = ?",
                            (salt, verifier, pw_key.encrypt(dek), name),
                        )
                        self.db.execute(
                            "UPDATE history SET pw = NULL "
                            "WHERE owner = ? AND COALESCE(is_private, 0) = 0",
                            (name,),
                        )
                        self.db.execute(
                            "UPDATE libraries SET pw = NULL "
                            "WHERE owner = ? AND COALESCE(is_private, 0) = 0 "
                            "AND pw_scope = 'normal'",
                            (name,),
                        )
                        self.db.execute(
                            "UPDATE library_sources SET pw = NULL "
                            "WHERE library_id IN ("
                            "SELECT id FROM libraries WHERE owner = ? AND COALESCE(is_private, 0) = 0"
                            ") AND pw_scope = 'normal'",
                            (name,),
                        )
                    if name == owner:
                        session["dek"] = dek
                        session["key"] = Fernet(dek)
                        for tok, active in list(self.logins.items()):
                            if active["name"] == name and active is not session:
                                self.revoke_session(tok)
                    else:
                        for tok, active in list(self.logins.items()):
                            if active["name"] == name:
                                self.revoke_session(tok)
                    self._invalidate_user_cache(name)
                self.db.add_audit(owner, request.get("client_ip", ""), "admin_reset", name)
            elif action in ("active", "editor", "admin", "delete", "roots"):
                target = self.get_user(name)
                if not target:
                    return fail("用户不存在。")
                if action in ("active", "admin", "delete") and name == owner:
                    return fail("不能对自己执行此操作，以免锁死管理员账号。", 400)
                if (
                    target["admin"]
                    and (
                        action in ("delete", "admin")
                        or (action == "active" and target["active"])
                    )
                    and self.count_active_admins() <= 1
                ):
                    return fail("系统至少需要保留一个启用的管理员账号。", 400)
                if action == "roots":
                    raw_roots = str(payload.get("local_roots", "")).strip()
                    if len(raw_roots) > 500 or "\x00" in raw_roots:
                        return fail("本地目录权限配置过长或无效。")
                    self.db.execute(
                        "UPDATE users SET local_roots = ? WHERE name = ?",
                        (raw_roots, name),
                    )
                    self.db.commit()
                elif action == "delete":
                    with self.db.conn:
                        self.db.execute(
                            "DELETE FROM library_sources WHERE library_id IN ("
                            "SELECT id FROM libraries WHERE owner = ?)",
                            (name,),
                        )
                        for table, col in (
                            ("history", "owner"),
                            ("shelves", "owner"),
                            ("catalog", "owner"),
                            ("progress", "owner"),
                            ("bookmarks", "owner"),
                            ("private_items", "owner"),
                            ("libraries", "owner"),
                            ("users", "name"),
                        ):
                            self.db.execute(f"DELETE FROM {table} WHERE {col} = ?", (name,))
                else:
                    self.db.execute(_TOGGLE_SQL[action], (name,))
                    self.db.commit()
                self._invalidate_user_cache(name)
                for tok, active in list(self.logins.items()):
                    if active["name"] == name:
                        self.revoke_session(tok)
                self.db.add_audit(owner, request.get("client_ip", ""), f"admin_{action}", name)
            else:
                return fail("未知的操作类型。", 400)

        users = self.db.execute(
            "SELECT name, admin, editor, active, COALESCE(local_roots, '') AS local_roots "
            "FROM users ORDER BY admin DESC, name"
        )
        res_body: dict[str, Any] = {
            "users": [dict(row) for row in users],
            "self_name": session["name"],
        }
        if renamed_info is not None:
            res_body["renamed"] = renamed_info
        return web.json_response(res_body)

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

    async def handle_private_password(self, request: web.Request) -> web.Response:
        session = request["a"]
        owner = session["name"]
        try:
            payload = await _parse_json(request)
        except ValueError as exc:
            return fail(str(exc), 400)

        normal_pw = payload.get("normal_pw")
        action = str(payload.get("action", "set")).strip().lower()
        if not isinstance(normal_pw, str) or not normal_pw:
            return fail("请填写当前普通登录密码。", 400)

        user = self.get_user(owner)
        async with self.auth_limit:
            norm_verifier, norm_pw_key = await asyncio.to_thread(
                derive_credentials, normal_pw, user["salt"]
            )
        if not hmac.compare_digest(norm_verifier, user["verifier"]):
            return fail("当前普通登录密码错误。", 400)

        if action == "clear":
            with self.db.conn:
                self.db.execute(
                    "UPDATE users SET private_salt = NULL, private_verifier = NULL, "
                    "normal_key_by_priv = NULL WHERE name = ?",
                    (owner,),
                )
                self.db.execute(
                    "UPDATE history SET pw = NULL WHERE owner = ? AND is_private = 1",
                    (owner,),
                )
                self.db.execute(
                    "UPDATE libraries SET pw = NULL "
                    "WHERE owner = ? AND is_private = 1 AND pw_scope = 'private'",
                    (owner,),
                )
                self.db.execute(
                    "UPDATE library_sources SET pw = NULL "
                    "WHERE library_id IN ("
                    "SELECT id FROM libraries WHERE owner = ? AND is_private = 1"
                    ") AND pw_scope = 'private'",
                    (owner,),
                )
            self._invalidate_user_cache(owner)
            for tok, active in list(self.logins.items()):
                if (
                    active["name"] == owner
                    and active.get("private_mode")
                    and active is not session
                ):
                    self.revoke_session(tok)
            if session.get("private_mode"):
                session["private_mode"] = False
                session["private_key"] = None
                session["lib_private"] = False
                lib = session.pop("lib", None)
                if lib:
                    asyncio.create_task(asyncio.to_thread(lib.disconnect))
                session["library_id"] = None
                session["key"] = self._ensure_normal_dek(user, norm_pw_key)[1]
            return self.user_info_response(session)

        new_priv = payload.get("pw")
        if not isinstance(new_priv, str) or not 1 <= len(new_priv) <= 256:
            return fail("独立空间密码需为 1 至 256 个字符。", 400)
        if new_priv == normal_pw:
            return fail("独立空间密码不能与普通密码相同。", 400)

        dek, _ = await asyncio.to_thread(self._ensure_normal_dek, user, norm_pw_key)
        priv_salt = os.urandom(16)
        async with self.auth_limit:
            priv_verifier, new_priv_key = await asyncio.to_thread(
                derive_credentials, new_priv, priv_salt
            )

        old_priv_key: Fernet | None = session.get("private_key")
        with self.db.conn:
            if old_priv_key is not None:
                hist_rows = self.db.execute(
                    "SELECT rowid, pw FROM history WHERE owner = ? AND is_private = 1 AND pw IS NOT NULL",
                    (owner,),
                ).fetchall()
                for r in hist_rows:
                    try:
                        pt = old_priv_key.decrypt(r["pw"])
                        self.db.execute(
                            "UPDATE history SET pw = ? WHERE rowid = ?",
                            (new_priv_key.encrypt(pt), r["rowid"]),
                        )
                    except InvalidToken:
                        self.db.execute(
                            "UPDATE history SET pw = NULL WHERE rowid = ?",
                            (r["rowid"],),
                        )
                lib_rows = self.db.execute(
                    "SELECT id, pw FROM libraries "
                    "WHERE owner = ? AND is_private = 1 AND pw_scope = 'private' AND pw IS NOT NULL",
                    (owner,),
                ).fetchall()
                for r in lib_rows:
                    try:
                        pt = old_priv_key.decrypt(r["pw"])
                        self.db.execute(
                            "UPDATE libraries SET pw = ? WHERE id = ?",
                            (new_priv_key.encrypt(pt), r["id"]),
                        )
                    except InvalidToken:
                        self.db.execute(
                            "UPDATE libraries SET pw = NULL WHERE id = ?",
                            (r["id"],),
                        )
                src_rows = self.db.execute(
                    "SELECT ls.id, ls.pw FROM library_sources ls "
                    "JOIN libraries l ON ls.library_id = l.id "
                    "WHERE l.owner = ? AND l.is_private = 1 "
                    "AND ls.pw_scope = 'private' AND ls.pw IS NOT NULL",
                    (owner,),
                ).fetchall()
                for r in src_rows:
                    try:
                        pt = old_priv_key.decrypt(r["pw"])
                        self.db.execute(
                            "UPDATE library_sources SET pw = ? WHERE id = ?",
                            (new_priv_key.encrypt(pt), r["id"]),
                        )
                    except InvalidToken:
                        self.db.execute(
                            "UPDATE library_sources SET pw = NULL WHERE id = ?",
                            (r["id"],),
                        )
            elif user["private_verifier"]:
                self.db.execute(
                    "UPDATE history SET pw = NULL WHERE owner = ? AND is_private = 1",
                    (owner,),
                )
                self.db.execute(
                    "UPDATE libraries SET pw = NULL "
                    "WHERE owner = ? AND is_private = 1 AND pw_scope = 'private'",
                    (owner,),
                )
                self.db.execute(
                    "UPDATE library_sources SET pw = NULL "
                    "WHERE library_id IN ("
                    "SELECT id FROM libraries WHERE owner = ? AND is_private = 1"
                    ") AND pw_scope = 'private'",
                    (owner,),
                )
            self.db.execute(
                "UPDATE users SET private_salt = ?, private_verifier = ?, "
                "normal_key_by_priv = ? WHERE name = ?",
                (priv_salt, priv_verifier, new_priv_key.encrypt(dek), owner),
            )
        self._invalidate_user_cache(owner)

        if session.get("private_mode"):
            session["private_key"] = new_priv_key
        for tok, active in list(self.logins.items()):
            if (
                active["name"] == owner
                and active.get("private_mode")
                and active is not session
            ):
                self.revoke_session(tok)
        return self.user_info_response(session)

    async def handle_audit(self, request: web.Request) -> web.Response:
        if not request["u"]["admin"]:
            return fail("需要管理员权限。", 403)
        try:
            limit = int(request.query.get("limit", "50"))
        except ValueError:
            limit = 50
        return web.json_response({"logs": self.db.list_audit(limit)})
