"""Hot-reloadable runtime system settings persisted in SQLite."""

from __future__ import annotations

import logging
from typing import Any

from aiohttp import web

from moyu.accounts import fail
from moyu.config import (
    Config,
    _parse_bool,
    _parse_list,
    _parse_networks,
    _parse_optional_networks,
    is_ip_allowed,
    is_private_or_loopback,
    normalize_ip,
)
from moyu.db import Database

logger = logging.getLogger("moyu.sysconfig")

VALID_COOKIE_MODES = frozenset({"auto", "true", "false"})
VALID_LOG_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR"})

SETTING_KEYS: dict[str, str] = {
    "trust_proxy": "sys_trust_proxy",
    "cookie_secure_mode": "sys_cookie_secure_mode",
    "allowed_hosts": "sys_allowed_hosts",
    "allowed_client_nets": "sys_allowed_client_nets",
    "allowed_nas_nets": "sys_allowed_nas_nets",
    "allow_public_webdav": "sys_allow_public_webdav",
    "webdav_verify_tls": "sys_webdav_verify_tls",
    "default_user_local_roots": "sys_default_user_local_roots",
    "log_level": "sys_log_level",
}


def _compute_cookie_secure(mode: str, tls_enabled: bool, trust_proxy: bool) -> bool:
    if mode == "auto":
        return bool(tls_enabled)
    return mode == "true"


def _validate_hosts(raw: str) -> tuple[str, ...]:
    hosts = _parse_list(raw)
    for h in hosts:
        if any(ch in h for ch in " \t\r\n/@"):
            raise ValueError(f"Host 白名单项格式无效: {h!r}")
    return hosts


def _is_host_allowed_for(host: str, allowed_hosts: tuple[str, ...]) -> bool:
    if not host or any(ch in host for ch in " \t\r\n/@"):
        return False
    if not allowed_hosts:
        return True
    if host in allowed_hosts:
        return True
    hostname = host.rsplit(":", 1)[0] if ":" in host and not host.startswith("[") else host
    return hostname in allowed_hosts


def _apply_log_level(level: str) -> None:
    lvl = getattr(logging, level, logging.INFO)
    logging.getLogger().setLevel(lvl)
    logging.getLogger("moyu").setLevel(lvl)


class SystemConfigService:
    """Manages runtime-mutable Config fields with SQLite persistence."""

    def __init__(self, db: Database, config: Config) -> None:
        self.db = db
        self.config = config
        self._baseline: dict[str, Any] = {
            "trust_proxy": config.trust_proxy,
            "cookie_secure_mode": config.cookie_secure_mode,
            "cookie_secure": config.cookie_secure,
            "allowed_hosts": config.allowed_hosts,
            "allowed_client_nets": config.allowed_client_nets,
            "allowed_nas_nets": config.allowed_nas_nets,
            "allow_public_webdav": config.allow_public_webdav,
            "webdav_verify_tls": config.webdav_verify_tls,
            "default_user_local_roots": config.default_user_local_roots,
            "log_level": config.log_level,
        }
        self._overridden: set[str] = set()
        self.load_from_db()

    def _set_attr(self, name: str, value: Any) -> None:
        object.__setattr__(self.config, name, value)

    def _sync_cookie_secure(self) -> None:
        eff = _compute_cookie_secure(
            self.config.cookie_secure_mode,
            self.config.tls_enabled,
            self.config.trust_proxy,
        )
        self._set_attr("cookie_secure", eff)

    def load_from_db(self) -> None:
        self._overridden.clear()
        log_overridden = False
        for field_name, db_key in SETTING_KEYS.items():
            row = self.db.execute(
                "SELECT value FROM settings WHERE key = ?", (db_key,)
            ).fetchone()
            if not row or row[0] is None:
                continue
            raw = str(row[0])
            try:
                if field_name in (
                    "trust_proxy",
                    "allow_public_webdav",
                    "webdav_verify_tls",
                ):
                    self._set_attr(field_name, _parse_bool(raw, False))
                elif field_name == "cookie_secure_mode":
                    mode = raw.strip().lower()
                    if mode not in VALID_COOKIE_MODES:
                        raise ValueError(f"invalid cookie_secure_mode: {raw!r}")
                    self._set_attr(field_name, mode)
                elif field_name == "allowed_hosts":
                    self._set_attr(field_name, _validate_hosts(raw))
                elif field_name == "allowed_client_nets":
                    self._set_attr(field_name, _parse_optional_networks(raw))
                elif field_name == "allowed_nas_nets":
                    self._set_attr(field_name, _parse_networks(raw))
                elif field_name == "default_user_local_roots":
                    self._set_attr(field_name, raw.strip()[:500] or "none")
                elif field_name == "log_level":
                    lvl = raw.strip().upper()
                    if lvl not in VALID_LOG_LEVELS:
                        raise ValueError(f"invalid log_level: {raw!r}")
                    self._set_attr(field_name, lvl)
                    log_overridden = True
                self._overridden.add(field_name)
            except Exception as exc:
                logger.warning("Ignoring invalid persisted setting %s: %s", db_key, exc)

        self._sync_cookie_secure()
        if log_overridden:
            _apply_log_level(self.config.log_level)

    def to_dict(self) -> dict[str, Any]:
        cfg = self.config
        return {
            "trust_proxy": cfg.trust_proxy,
            "cookie_secure_mode": cfg.cookie_secure_mode,
            "cookie_secure_effective": cfg.cookie_secure,
            "allowed_hosts": ", ".join(cfg.allowed_hosts),
            "allowed_client_nets": ", ".join(str(n) for n in cfg.allowed_client_nets),
            "allowed_nas_nets": ", ".join(str(n) for n in cfg.allowed_nas_nets),
            "allow_public_webdav": cfg.allow_public_webdav,
            "webdav_verify_tls": cfg.webdav_verify_tls,
            "default_user_local_roots": cfg.default_user_local_roots,
            "log_level": cfg.log_level,
            "tls_enabled": cfg.tls_enabled,
            "local_roots": [str(p) for p in cfg.local_roots],
            "overridden": sorted(self._overridden),
        }

    async def handle_config(self, request: web.Request) -> web.Response:
        if not request["u"]["admin"]:
            return fail("仅管理员可修改系统设置。", 403)

        if request.method == "GET":
            return web.json_response(self.to_dict())

        try:
            payload = await request.json()
            if not isinstance(payload, dict):
                raise ValueError("请求体必须是 JSON 对象。")
        except Exception as exc:
            return fail(str(exc) or "请求体格式无效。", 400)

        client_ip = request.get("client_ip", request.remote or "")
        if payload.get("reset") is True:
            with self.db.conn:
                for db_key in SETTING_KEYS.values():
                    self.db.execute("DELETE FROM settings WHERE key = ?", (db_key,))
            for field_name, val in self._baseline.items():
                self._set_attr(field_name, val)
            self._overridden.clear()
            _apply_log_level(self.config.log_level)
            self.db.add_audit(
                request["u"]["name"], client_ip, "system_config_reset", ""
            )
            return web.json_response(self.to_dict())

        try:
            cfg = self.config
            cand_trust_proxy = (
                bool(payload["trust_proxy"])
                if "trust_proxy" in payload
                else cfg.trust_proxy
            )
            if "cookie_secure_mode" in payload:
                raw_mode = str(payload["cookie_secure_mode"]).strip().lower()
                if raw_mode not in VALID_COOKIE_MODES:
                    raise ValueError("Cookie Secure 策略必须是 auto、true 或 false。")
                cand_cookie_mode = raw_mode
            else:
                cand_cookie_mode = cfg.cookie_secure_mode

            if "allowed_hosts" in payload:
                cand_allowed_hosts = _validate_hosts(str(payload["allowed_hosts"]))
            else:
                cand_allowed_hosts = cfg.allowed_hosts

            if "allowed_client_nets" in payload:
                raw_cn = str(payload["allowed_client_nets"]).strip()
                try:
                    cand_client_nets = _parse_optional_networks(raw_cn)
                except ValueError as exc:
                    raise ValueError(f"客户端网段 CIDR 格式无效: {exc}") from exc
            else:
                cand_client_nets = cfg.allowed_client_nets

            if "allowed_nas_nets" in payload:
                raw_nn = str(payload["allowed_nas_nets"]).strip()
                if not raw_nn:
                    raise ValueError("允许连接的 NAS / 存储网段不能为空。")
                try:
                    cand_nas_nets = _parse_networks(raw_nn)
                except ValueError as exc:
                    raise ValueError(f"NAS / 存储网段 CIDR 格式无效: {exc}") from exc
            else:
                cand_nas_nets = cfg.allowed_nas_nets

            cand_allow_pub_wd = (
                bool(payload["allow_public_webdav"])
                if "allow_public_webdav" in payload
                else cfg.allow_public_webdav
            )
            cand_wd_verify_tls = (
                bool(payload["webdav_verify_tls"])
                if "webdav_verify_tls" in payload
                else cfg.webdav_verify_tls
            )
            cand_default_roots = (
                str(payload["default_user_local_roots"]).strip()[:500] or "none"
                if "default_user_local_roots" in payload
                else cfg.default_user_local_roots
            )
            if "log_level" in payload:
                lvl = str(payload["log_level"]).strip().upper()
                if lvl not in VALID_LOG_LEVELS:
                    raise ValueError("日志级别必须是 DEBUG、INFO、WARNING 或 ERROR。")
                cand_log_level = lvl
            else:
                cand_log_level = cfg.log_level
        except ValueError as exc:
            return fail(str(exc), 400)

        # Anti-lockout validation using the *candidate* trust_proxy and allowlists
        try:
            peer_ip = normalize_ip(request.remote or "")
            cand_ip = peer_ip
            if cand_trust_proxy and is_private_or_loopback(peer_ip):
                for candidate in (
                    request.headers.get("X-Forwarded-For", "").split(",")[0].strip(),
                    request.headers.get("X-Real-IP", "").strip(),
                ):
                    if candidate:
                        try:
                            cand_ip = normalize_ip(candidate)
                        except ValueError:
                            pass
                        break
        except ValueError:
            return fail(
                "防锁死校验未通过：无法解析当前访问 IP，已取消保存。", 400
            )
        if cand_client_nets and not is_ip_allowed(cand_ip, cand_client_nets):
            return fail(
                f"防锁死校验未通过：当前访问 IP ({cand_ip}) 不在新的允许客户端网段内，已取消保存。",
                400,
            )
        if cand_allowed_hosts and not _is_host_allowed_for(
            request.host, cand_allowed_hosts
        ):
            return fail(
                f"防锁死校验未通过：当前访问域名 ({request.host}) 不在新的 Host 白名单中，已取消保存。",
                400,
            )

        updates: dict[str, tuple[Any, str]] = {
            "trust_proxy": (cand_trust_proxy, "true" if cand_trust_proxy else "false"),
            "cookie_secure_mode": (cand_cookie_mode, cand_cookie_mode),
            "allowed_hosts": (cand_allowed_hosts, ", ".join(cand_allowed_hosts)),
            "allowed_client_nets": (
                cand_client_nets,
                ", ".join(str(n) for n in cand_client_nets),
            ),
            "allowed_nas_nets": (
                cand_nas_nets,
                ", ".join(str(n) for n in cand_nas_nets),
            ),
            "allow_public_webdav": (
                cand_allow_pub_wd,
                "true" if cand_allow_pub_wd else "false",
            ),
            "webdav_verify_tls": (
                cand_wd_verify_tls,
                "true" if cand_wd_verify_tls else "false",
            ),
            "default_user_local_roots": (cand_default_roots, cand_default_roots),
            "log_level": (cand_log_level, cand_log_level),
        }

        changed: list[str] = []
        with self.db.conn:
            for field_name, (typed_val, serialized) in updates.items():
                if field_name in payload:
                    self.db.execute(
                        "INSERT OR REPLACE INTO settings VALUES(?, ?)",
                        (SETTING_KEYS[field_name], serialized),
                    )
                    self._set_attr(field_name, typed_val)
                    self._overridden.add(field_name)
                    changed.append(field_name)

        self._sync_cookie_secure()
        if "log_level" in changed:
            _apply_log_level(self.config.log_level)
        if changed:
            self.db.add_audit(
                request["u"]["name"],
                client_ip,
                "system_config_updated",
                ", ".join(changed),
            )
        return web.json_response(self.to_dict())
