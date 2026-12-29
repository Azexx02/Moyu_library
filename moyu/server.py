"""aiohttp web application factory, security middleware, and server runner."""

from __future__ import annotations

import asyncio
import collections
import io
import logging
import os
import re
import ssl
import tempfile
import time
import urllib.parse
import zipfile
from collections import OrderedDict
from pathlib import Path
from typing import AsyncIterator

from aiohttp import web
from PIL import Image, ImageOps, features

from moyu.accounts import AccountService, fail
from moyu.archives import ALL_ARCHIVE_EXTS
from moyu.config import (
    Config,
    is_ip_allowed,
    is_loopback,
    is_private_or_loopback,
    normalize_ip,
)
from moyu.db import Database
from moyu.documents import DocumentService
from moyu.libraries import LibrarySourceService, effective_user_local_roots
from moyu.library import DOC_EXTS, CompositeLibrary, Library, configure_smb, detect_image_mime
from moyu.shelves import ShelfService
from moyu.storage import (
    LocalBackend,
    create_backend,
    create_local_subdir,
    detect_protocol,
    list_local_subdirs,
)
from moyu.sysconfig import SystemConfigService
from moyu.translate import TranslationService
from moyu.variants import BookVariantService

ALLOWED_UPLOAD_EXTS = frozenset(DOC_EXTS + ALL_ARCHIVE_EXTS)

PAGE_CACHE_MAX_BYTES = 64 * 1024 * 1024
PAGE_CACHE_MAX_ITEM_BYTES = 16 * 1024 * 1024
OPT_PAGE_MAX_DIM = 2000
OPT_PAGE_QUALITY = 82
OPT_PASS_JPEG_BYTES = 450_000
OPT_PASS_WEBP_BYTES = 600_000
_HAS_WEBP = bool(features.check("webp"))


def _optimize_page_image(data: bytes, mime: str) -> tuple[bytes, str]:
    if not _HAS_WEBP or mime == "gif":
        return data, mime
    if mime in ("webp", "avif") and len(data) <= OPT_PASS_WEBP_BYTES:
        return data, mime
    if mime == "jpeg" and len(data) <= OPT_PASS_JPEG_BYTES:
        return data, mime
    try:
        with Image.open(io.BytesIO(data)) as im:
            im = ImageOps.exif_transpose(im)
            if max(im.width, im.height) > OPT_PAGE_MAX_DIM:
                im.thumbnail((OPT_PAGE_MAX_DIM, OPT_PAGE_MAX_DIM))
            has_alpha = im.mode in ("RGBA", "LA") or (
                im.mode == "P" and "transparency" in im.info
            )
            conv = im.convert("RGBA" if has_alpha else "RGB")
            buf = io.BytesIO()
            conv.save(buf, "WEBP", quality=OPT_PAGE_QUALITY, method=1)
            out = buf.getvalue()
            if len(out) < len(data):
                return out, "webp"
    except Exception:
        pass
    return data, mime

_MIME_TO_EXT = {
    "webp": "webp",
    "jpeg": "jpg",
    "png": "png",
    "gif": "gif",
    "avif": "avif",
    "bmp": "bmp",
}


def _pack_book_to_cbz(lib: Library, book: object, max_bytes: int) -> Path:
    """Pack a folder comic or non-ZIP archive into a temporary stored CBZ file."""
    files = getattr(book, "files", [])
    if not files:
        raise ValueError("漫画没有可打包的页面。")
    fd, tmp_name = tempfile.mkstemp(prefix="moyu_dl_", suffix=".cbz")
    os.close(fd)
    tmp_path = Path(tmp_name)
    total = 0
    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_STORED) as zf:
            for idx in range(1, len(files) + 1):
                raw = lib.read_page_bytes(book, idx)  # type: ignore[arg-type]
                total += len(raw)
                if total > max_bytes:
                    raise ValueError(f"打包体积超过 {max_bytes // (1024 * 1024)} MiB 上限。")
                mime = detect_image_mime(raw)
                ext = _MIME_TO_EXT.get(mime, "bin")
                zf.writestr(f"{idx:04d}.{ext}", raw)
        return tmp_path
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


logger = logging.getLogger("moyu.server")

STATIC_DIR = Path(__file__).resolve().parent / "static"

CONFIG_KEY = web.AppKey("config", Config)
DB_KEY = web.AppKey("db", Database)
ACCOUNTS_KEY = web.AppKey("accounts", AccountService)
LIBRARY_SOURCES_KEY = web.AppKey("library_sources", LibrarySourceService)
SHELVES_KEY = web.AppKey("shelves", ShelfService)
DOCUMENTS_KEY = web.AppKey("documents", DocumentService)
TRANSLATOR_KEY = web.AppKey("translator", TranslationService)
SYSCONFIG_KEY = web.AppKey("sysconfig", SystemConfigService)
VARIANTS_KEY = web.AppKey("variants", BookVariantService)

PUBLIC_PATHS = frozenset(
    {"/", "/app.js", "/style.css", "/signin", "/manifest.json", "/icon.svg", "/sw.js"}
)
NO_LIB_PATHS = frozenset(
    {
        "/me",
        "/connect",
        "/logout",
        "/exit",
        "/admin",
        "/password",
        "/forget",
        "/private-password",
        "/private-items",
        "/libraries",
        "/libraries/delete",
        "/translate/config",
        "/translate/models",
        "/translate/models/download",
        "/translate/models/delete",
        "/translate/fonts",
        "/translate/fonts/upload",
        "/translate/fonts/delete",
        "/variants/jobs",
        "/system/config",
        "/sessions",
        "/audit",
        "/profile/export",
        "/profile/import",
        "/local/browse",
        "/local/mkdir",
    }
)

CSP = (
    "default-src 'self'; "
    "img-src 'self' data:; "
    "style-src 'self' 'unsafe-inline'; "
    "worker-src 'self'; "
    "frame-ancestors 'none'; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "form-action 'self'"
)


def _from_trusted_proxy(request: web.Request, config: Config) -> bool:
    if not config.trust_proxy:
        return False
    try:
        peer_ip = normalize_ip(request.remote or "")
    except ValueError:
        return False
    return is_private_or_loopback(peer_ip)


def _extract_client_ip(request: web.Request, config: Config):
    if _from_trusted_proxy(request, config):
        for candidate in (
            request.headers.get("X-Forwarded-For", "").split(",")[0].strip(),
            request.headers.get("X-Real-IP", "").strip(),
        ):
            if candidate:
                try:
                    return normalize_ip(candidate)
                except ValueError:
                    break
    return normalize_ip(request.remote or "")


def _parse_forwarded_header(raw: str) -> tuple[str, str]:
    """Parse the first entry of an RFC 7239 ``Forwarded`` header into ``(proto, host)``."""
    proto = ""
    host = ""
    first = raw.split(",", 1)[0]
    for part in first.split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        key = k.strip().lower()
        val = v.strip().strip('"').strip()
        if key == "proto" and val.lower() in ("http", "https"):
            proto = val.lower()
        elif key == "host" and val:
            host = val
    return proto, host


def _has_explicit_port(host: str) -> bool:
    if host.startswith("["):
        return "]:" in host
    return ":" in host


def _extract_hostname(host: str) -> str:
    h = host.strip()
    if h.startswith("["):
        end = h.find("]")
        return h[: end + 1].lower() if end != -1 else h.lower()
    if ":" in h:
        return h.rsplit(":", 1)[0].lower()
    return h.lower()


def _expected_scheme(request: web.Request, config: Config) -> str:
    if _from_trusted_proxy(request, config):
        proto = request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
        if proto in ("http", "https"):
            return proto
        fwd_proto, _ = _parse_forwarded_header(request.headers.get("Forwarded", ""))
        if fwd_proto in ("http", "https"):
            return fwd_proto
    return "https" if config.tls_enabled else "http"


def _expected_origins(request: web.Request, config: Config) -> set[str]:
    trusted_proxy = _from_trusted_proxy(request, config)
    scheme = _expected_scheme(request, config)
    origins: set[str] = {f"{scheme}://{request.host}"}
    if not config.tls_enabled:
        origins.add(f"https://{request.host}")

    if trusted_proxy:
        _, fwd_host = _parse_forwarded_header(request.headers.get("Forwarded", ""))
        candidates: list[str] = [request.host]
        xf_host = request.headers.get("X-Forwarded-Host", "").split(",")[0].strip()
        for h in (xf_host, fwd_host):
            if h and _is_host_allowed(h, config) and h not in candidates:
                candidates.append(h)

        xf_port = request.headers.get("X-Forwarded-Port", "").split(",")[0].strip()
        port_int = int(xf_port) if xf_port.isdecimal() else 0
        valid_port = 1 <= port_int <= 65535
        default_port = 443 if scheme == "https" else 80

        for h in candidates:
            origins.add(f"{scheme}://{h}")
            if not config.tls_enabled:
                origins.add(f"https://{h}")
            if valid_port and port_int != default_port and not _has_explicit_port(h):
                origins.add(f"{scheme}://{h}:{port_int}")
                if not config.tls_enabled:
                    origins.add(f"https://{h}:{port_int}")

    return origins


def _is_post_origin_allowed(request: web.Request, config: Config) -> bool:
    if request.headers.get("X-Moyu") != "1":
        return False
    sec_fetch_site = request.headers.get("Sec-Fetch-Site", "").strip().lower()
    if sec_fetch_site and sec_fetch_site != "same-origin":
        return False

    origin = request.headers.get("Origin", "").strip()
    parsed = urllib.parse.urlsplit(origin)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False
    if config.allowed_hosts and not _is_host_allowed(parsed.netloc, config):
        return False
    if origin in _expected_origins(request, config):
        return True

    if _from_trusted_proxy(request, config):
        if sec_fetch_site == "same-origin":
            return True
        _, fwd_host = _parse_forwarded_header(request.headers.get("Forwarded", ""))
        xf_host = request.headers.get("X-Forwarded-Host", "").split(",")[0].strip()
        candidate_hostnames = {
            _extract_hostname(h) for h in (request.host, xf_host, fwd_host) if h
        }
        if _extract_hostname(parsed.netloc) in candidate_hostnames and (
            not config.tls_enabled or parsed.scheme == "https"
        ):
            return True

    return False


def _is_host_allowed(host: str, config: Config) -> bool:
    if not host or any(ch in host for ch in " \t\r\n/@"):
        return False
    if not config.allowed_hosts:
        return True
    if host in config.allowed_hosts:
        return True
    hostname = host.rsplit(":", 1)[0] if ":" in host and not host.startswith("[") else host
    return hostname in config.allowed_hosts


def create_app(config: Config | None = None) -> web.Application:
    """Create and configure the Moyu aiohttp web application."""
    cfg = config or Config.from_env()
    db = Database(cfg.state_dir)
    sysconfig = SystemConfigService(db, cfg)
    library_sources = LibrarySourceService(db, cfg)
    shelves = ShelfService(db)
    translator = TranslationService(db, cfg)
    variants = BookVariantService(
        db, translator, cfg.state_dir, max_upload_bytes=cfg.max_upload_bytes
    )
    accounts = AccountService(db, cfg, library_sources=library_sources, variants=variants)
    documents = DocumentService(accounts, cfg)

    attempts: dict[str, list[float]] = collections.defaultdict(list)
    image_limits = asyncio.Semaphore(16)
    page_cache: OrderedDict[tuple[int, str, int, bool], tuple[bytes, str]] = OrderedDict()
    page_cache_bytes = 0
    _inflight_images: dict[tuple[int, str, int, bool], asyncio.Future[tuple[bytes, str]]] = {}

    def _evict_lib_caches(lib_id: int) -> None:
        nonlocal page_cache_bytes
        for ck in [k for k in page_cache if k[0] == lib_id]:
            entry = page_cache.pop(ck, None)
            if entry is not None:
                page_cache_bytes = max(0, page_cache_bytes - len(entry[0]))
        documents.evict_lib_cache(lib_id)

    @web.middleware
    async def guard(request: web.Request, handler):
        try:
            client_ip = _extract_client_ip(request, cfg)
        except ValueError:
            raise web.HTTPForbidden()

        if request.path == "/health" and request.method == "GET":
            if (
                not cfg.allowed_client_nets
                or is_loopback(client_ip)
                or is_ip_allowed(client_ip, cfg.allowed_client_nets)
            ):
                return await handler(request)
            raise web.HTTPForbidden()

        if cfg.allowed_client_nets and not is_ip_allowed(client_ip, cfg.allowed_client_nets):
            logger.warning("Blocked request from disallowed client IP: %s", client_ip)
            raise web.HTTPForbidden()

        trusted_proxy = _from_trusted_proxy(request, cfg)
        xf_host = request.headers.get("X-Forwarded-Host", "").split(",")[0].strip()
        host_ok = _is_host_allowed(request.host, cfg) or (
            trusted_proxy and bool(xf_host) and _is_host_allowed(xf_host, cfg)
        )
        if not host_ok:
            logger.warning("Blocked request with disallowed Host: %s", request.host)
            raise web.HTTPForbidden()

        request["client_ip"] = str(client_ip)
        request["trusted_proxy"] = trusted_proxy
        request["is_https"] = _expected_scheme(request, cfg) == "https"

        if request.method == "POST":
            if not _is_post_origin_allowed(request, cfg):
                origin = request.headers.get("Origin", "")
                expected = _expected_origins(request, cfg)
                logger.warning(
                    "CSRF/Origin check failed: path=%s origin=%r expected=%s host=%r "
                    "xf_proto=%r xf_host=%r xf_port=%r sec_fetch_site=%r x_moyu=%r trust_proxy=%s trusted_peer=%s",
                    request.path,
                    origin,
                    sorted(expected),
                    request.host,
                    request.headers.get("X-Forwarded-Proto", ""),
                    request.headers.get("X-Forwarded-Host", ""),
                    request.headers.get("X-Forwarded-Port", ""),
                    request.headers.get("Sec-Fetch-Site", ""),
                    request.headers.get("X-Moyu", ""),
                    cfg.trust_proxy,
                    trusted_proxy,
                )
                return fail(
                    "请求同源校验失败：请确保反向代理透传 Host 与 X-Forwarded-Proto 请求头，"
                    "并在「管理中心 → 网络与安全」确认已开启信任反代。",
                    403,
                )

        if request.path not in PUBLIC_PATHS:
            if not accounts.authenticate(request):
                return fail("请先验证访问密码。", 401)
            if request.path not in NO_LIB_PATHS and not request.path.startswith("/libraries/"):
                lib = request["a"].get("lib")
                if not lib:
                    return fail("请先连接书库。", 428)
                lib.last = time.monotonic()
                request["lib"] = lib

        response = await handler(request)
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers.update(
            {
                "X-Content-Type-Options": "nosniff",
                "X-Frame-Options": "DENY",
                "Content-Security-Policy": CSP,
                "Referrer-Policy": "no-referrer",
            }
        )
        return response

    async def health(_request: web.Request) -> web.Response:
        return web.json_response({"status": "ok"})

    async def handle_static(request: web.Request) -> web.StreamResponse:
        name = request.path[1:] or "index.html"
        file_path = STATIC_DIR / name
        try:
            st = file_path.stat()
        except OSError:
            return web.FileResponse(file_path)
        etag = f'W/"{st.st_mtime_ns:x}-{st.st_size:x}"'
        headers = {"ETag": etag, "Cache-Control": "no-cache"}
        if request.headers.get("If-None-Match") == etag:
            return web.Response(status=304, headers=headers)
        return web.FileResponse(file_path, headers=headers)

    async def handle_connect(request: web.Request) -> web.Response:
        now = time.monotonic()
        client_ip = request.get("client_ip", request.remote or "unknown")
        recent = [t for t in attempts[client_ip] if now - t < 60]
        attempts[client_ip] = recent
        active_libs = sum(1 for a in accounts.logins.values() if a.get("lib"))
        if active_libs >= cfg.max_connections:
            return fail("连接次数过多，请稍后再试。", 429)

        try:
            payload = await request.json()
            if not isinstance(payload, dict):
                raise ValueError("请求体必须是有效的 JSON 对象。")
            raw_lib_id = str(payload.get("library_id", "")).strip()
            rate_limit = 30 if raw_lib_id else 6
            if len(recent) >= rate_limit:
                return fail("连接次数过多，请稍后再试。", 429)

            eff_local_roots, _ = effective_user_local_roots(request["u"], cfg, db)
            is_private_conn = False
            connected_lib_id: str | None = None
            save_lib_after = False

            if raw_lib_id in ("virtual:all", "virtual:private"):
                only_private = raw_lib_id == "virtual:private"
                if only_private and not request["a"].get("private_mode"):
                    return fail("仅在独立空间下可查看。", 403)
                priv_keys_now = shelves.private_item_keys(request["u"]["name"])
                candidates, faults = library_sources.list_virtual_sources(
                    request["u"],
                    request["a"],
                    only_private=only_private,
                    include_normal_for_private_items=bool(only_private and priv_keys_now),
                )
                sub_sources: list[tuple[str, bool, Library]] = []
                for entry in candidates:
                    try:
                        local_roots_arg = (
                            (*eff_local_roots, Path(entry["path"]))
                            if entry["protocol"] == "local"
                            else eff_local_roots
                        )
                        sub_backend = create_backend(
                            entry["path"],
                            entry["login"],
                            entry["pw"],
                            cfg,
                            entry["protocol"],
                            allowed_local_roots=local_roots_arg,
                        )
                        sub_lib = Library(
                            sub_backend,
                            max_image_bytes=cfg.max_image_bytes,
                            max_archive_bytes=cfg.max_archive_bytes,
                            is_shared=bool(entry.get("is_shared")),
                            db=db,
                            persist_index=not bool(entry["is_private"]),
                        )
                        sub_sources.append((entry["name"], bool(entry["is_private"]), sub_lib))
                    except Exception as exc:
                        faults.append(
                            {
                                "name": entry["name"],
                                "protocol": entry["protocol"],
                                "path": entry["path"],
                                "error": str(exc).strip() or "存储源连接失败",
                            }
                        )
                        continue
                if not sub_sources:
                    return fail(
                        "当前没有已就绪的独立空间书库。"
                        if only_private
                        else "当前没有已就绪的可连接书库。"
                    )
                recent.append(now)
                comp_lib = CompositeLibrary(
                    sub_sources,
                    display_name="仅独立空间" if only_private else "全部书库",
                    only_private=only_private,
                    initial_errors=faults,
                    db=db,
                )
                hydrated, is_fresh = comp_lib.hydrate_from_index()
                session = request["a"]
                if session not in accounts.logins.values():
                    await asyncio.to_thread(comp_lib.disconnect)
                    return fail("请重新登录。", 401)
                prev_lib = session.pop("lib", None)
                if prev_lib:
                    _evict_lib_caches(id(prev_lib))
                    asyncio.create_task(asyncio.to_thread(prev_lib.disconnect))
                session["lib"] = comp_lib
                session["lib_private"] = only_private
                session["lib_shared"] = False
                session["library_id"] = raw_lib_id
                if not (hydrated and is_fresh):
                    comp_lib.task = asyncio.create_task(comp_lib.scan())
                return accounts.user_info_response(session)

            if raw_lib_id:
                resolved_lib = library_sources.resolve_for_connect(
                    request["u"], request["a"], raw_lib_id
                )
                sources_list = resolved_lib.get("sources") or [resolved_lib]
                is_private_conn = bool(resolved_lib["is_private"])
                is_shared_conn = bool(resolved_lib.get("is_shared"))
                connected_lib_id = str(resolved_lib["id"])
                if len(sources_list) > 1:
                    sub_sources_multi: list[tuple[str, bool, Library]] = []
                    faults_multi: list[dict[str, str]] = []
                    for src in sources_list:
                        if src["protocol"] == "local" and not src.get("exists", True):
                            faults_multi.append(
                                {
                                    "name": resolved_lib["name"],
                                    "protocol": src["protocol"],
                                    "path": src["path"],
                                    "error": "本地目录不存在或尚未挂载",
                                }
                            )
                            continue
                        try:
                            src_roots = (
                                (*eff_local_roots, Path(src["path"]))
                                if src["protocol"] == "local" and src.get("allow_assigned_local")
                                else eff_local_roots
                            )
                            sub_backend = create_backend(
                                src["path"],
                                src["login"],
                                src["pw"],
                                cfg,
                                src["protocol"],
                                allowed_local_roots=src_roots,
                            )
                            sub_lib = Library(
                                sub_backend,
                                max_image_bytes=cfg.max_image_bytes,
                                max_archive_bytes=cfg.max_archive_bytes,
                                is_shared=is_shared_conn,
                                db=db,
                                persist_index=not is_private_conn,
                            )
                            sub_sources_multi.append(
                                (resolved_lib["name"], is_private_conn, sub_lib)
                            )
                        except Exception as exc:
                            faults_multi.append(
                                {
                                    "name": resolved_lib["name"],
                                    "protocol": src["protocol"],
                                    "path": src["path"],
                                    "error": str(exc).strip() or "存储源连接失败",
                                }
                            )
                    if not sub_sources_multi:
                        first_err = faults_multi[0]["error"] if faults_multi else "没有可用的存储源。"
                        return fail(f"连接失败：{first_err}")
                    recent.append(now)
                    comp_lib = CompositeLibrary(
                        sub_sources_multi,
                        display_name=resolved_lib["name"],
                        only_private=is_private_conn,
                        initial_errors=faults_multi,
                        db=db,
                    )
                    hydrated, is_fresh = comp_lib.hydrate_from_index()
                    session = request["a"]
                    if session not in accounts.logins.values():
                        await asyncio.to_thread(comp_lib.disconnect)
                        return fail("请重新登录。", 401)
                    prev_lib = session.pop("lib", None)
                    if prev_lib:
                        _evict_lib_caches(id(prev_lib))
                        asyncio.create_task(asyncio.to_thread(prev_lib.disconnect))
                    session["lib"] = comp_lib
                    session["lib_private"] = is_private_conn
                    session["lib_shared"] = is_shared_conn
                    session["library_id"] = connected_lib_id
                    if not (hydrated and is_fresh):
                        comp_lib.task = asyncio.create_task(comp_lib.scan())
                    return accounts.user_info_response(session)

                proto = resolved_lib["protocol"]
                raw_path = resolved_lib["path"]
                user = resolved_lib["login"]
                pw = resolved_lib["pw"]
                if proto == "local" and resolved_lib.get("allow_assigned_local"):
                    eff_local_roots = (*eff_local_roots, Path(raw_path))
            else:
                raw_path = str(payload.get("path", "")).strip()
                raw_proto = payload.get("protocol")
                proto = detect_protocol(raw_path, str(raw_proto) if raw_proto else None)
                user = str(payload.get("user", "")).strip()
                pw = payload.get("pw", "")
                if not isinstance(pw, str):
                    raise ValueError("无效的密码格式。")
                is_private_conn = bool(payload.get("private")) and bool(
                    request["a"].get("private_mode")
                )
                save_lib_after = bool(payload.get("save_library"))

                # Look up saved password for SMB / WebDAV when omitted
                if proto in ("smb", "webdav") and not pw and user:
                    tmp_backend = create_backend(
                        raw_path,
                        user,
                        pw or "placeholder",
                        cfg,
                        proto,
                        allowed_local_roots=eff_local_roots,
                    )
                    saved_pw = accounts.get_saved_password(
                        request["a"], tmp_backend.root_path, user
                    )
                    tmp_backend.close()
                    pw = saved_pw or ""

            backend = create_backend(
                raw_path,
                user,
                pw,
                cfg,
                proto,
                allowed_local_roots=eff_local_roots,
            )
        except Exception as exc:
            msg = str(exc).strip()
            if msg:
                return fail(msg)
            return fail(
                f"请填写有效的存储路径（SMB 需在 {cfg.nas_network_hint()} 网段）。"
            )

        recent.append(now)
        is_shared_single = (
            bool(resolved_lib.get("is_shared"))
            if raw_lib_id
            else bool(save_lib_after and payload.get("is_public") and not is_private_conn)
        )
        lib = Library(
            backend,
            max_image_bytes=cfg.max_image_bytes,
            max_archive_bytes=cfg.max_archive_bytes,
            is_shared=is_shared_single,
            db=db,
            persist_index=not is_private_conn,
        )
        hydrated, is_fresh = lib.hydrate_from_index()
        first = None
        if not hydrated:
            try:
                first = await asyncio.wait_for(asyncio.to_thread(lib.folder, lib.path), 20)
            except Exception as exc:
                asyncio.create_task(asyncio.to_thread(lib.disconnect))
                err_name = type(exc).__name__.lower()
                err_msg = str(exc).lower()
                if "logon" in err_name or "auth" in err_name or "authentication" in err_msg:
                    return fail("登录失败，请检查账号和密码。")
                if "denied" in err_name or "permission" in err_name or "denied" in err_msg:
                    return fail("该账号无权读取这个目录。")
                return fail("连接失败，请检查路径、服务状态和账号权限。")

        session = request["a"]
        if session not in accounts.logins.values():
            await asyncio.to_thread(lib.disconnect)
            return fail("请重新登录。", 401)

        prev_lib = session.pop("lib", None)
        if prev_lib:
            _evict_lib_caches(id(prev_lib))
            asyncio.create_task(asyncio.to_thread(prev_lib.disconnect))
        session["lib"] = lib
        session["lib_private"] = is_private_conn
        session["lib_shared"] = is_shared_single
        session["library_id"] = connected_lib_id

        if save_lib_after and not raw_lib_id:
            lib_name = (
                str(payload.get("library_name", "")).strip()
                or lib.display_name
                or backend.root_path
            )[:40]
            try:
                saved = library_sources.create_library(
                    request["u"],
                    session,
                    {
                        "name": lib_name,
                        "protocol": proto,
                        "path": backend.root_path,
                        "login": user,
                        "pw": pw if payload.get("save") else "",
                        "owner": request["u"]["name"],
                        "is_public": bool(payload.get("is_public")) and not is_private_conn,
                        "is_private": is_private_conn,
                    },
                )
                session["library_id"] = saved["id"]
            except (ValueError, PermissionError):
                pass
        elif not raw_lib_id and (payload.get("history") or payload.get("save")):
            save_pw = bool(payload.get("save")) and proto != "local" and bool(pw)
            accounts.remember_connection(
                session,
                backend.root_path,
                user,
                pw,
                save_pw,
                is_private=is_private_conn,
            )
        if not (hydrated and is_fresh):
            lib.task = asyncio.create_task(lib.scan(first))
        return accounts.user_info_response(session)

    async def handle_logout(request: web.Request) -> web.Response:
        session = request["a"]
        lib = session.pop("lib", None)
        session["lib_private"] = False
        session["lib_shared"] = False
        session["library_id"] = None
        if lib:
            _evict_lib_caches(id(lib))
            asyncio.create_task(asyncio.to_thread(lib.disconnect))
        return accounts.user_info_response(session)

    async def handle_books(request: web.Request) -> web.Response:
        lib = request["lib"]
        try:
            start = max(0, int(request.query.get("start", "0")))
        except ValueError:
            return fail("无效的分页参数。", 400)
        owner = request["u"]["name"]
        private_mode = bool(request["a"].get("private_mode"))
        include_private = bool(private_mode and request["a"].get("lib_private"))
        priv_keys = shelves.private_item_keys(owner)
        is_composite = isinstance(lib, CompositeLibrary)
        is_virtual = str(request["a"].get("library_id") or "").startswith("virtual:")
        show_priv_data = bool(include_private or (private_mode and is_virtual))

        if is_composite and lib.only_private:
            visible_items = [
                item
                for item in lib.items
                if lib.is_key_private(item[0]) or item[0] in priv_keys
            ]
        elif not private_mode and priv_keys:
            visible_items = [item for item in lib.items if item[0] not in priv_keys]
        else:
            visible_items = lib.items
        batch = visible_items[start:]
        parsed_slice = {
            item[0]: lib.parsed[item[0]]
            for item in batch
            if item[2] and item[0] in lib.parsed
        }
        effective_priv_keys = set(priv_keys)
        if is_virtual and private_mode:
            effective_priv_keys |= {
                k for k, info in lib.item_sources.items() if info.get("is_private")
            }
        extra_priv = (
            effective_priv_keys if (private_mode and not show_priv_data) else None
        )
        item_sources = (
            {
                item[0]: lib.item_sources[item[0]]["name"]
                for item in batch
                if item[0] in lib.item_sources
            }
            if is_virtual
            else {}
        )
        shared_keys = (
            {item[0] for item in batch if not (len(item) > 3 and item[3]) and lib.is_key_shared(item[0])}
            if is_virtual
            else (
                {item[0] for item in batch if not (len(item) > 3 and item[3])}
                if bool(request["a"].get("lib_shared"))
                else set()
            )
        )
        book_keys = [item[0] for item in batch if not (len(item) > 3 and item[3])]
        visible_variants = variants.list_visible_variants(
            owner,
            book_keys,
            private_mode=private_mode,
            shared_keys=shared_keys,
        )
        return web.json_response(
            {
                "items": batch,
                "shelves": shelves.names(owner, include_private=show_priv_data),
                "meta": shelves.lookup(
                    owner,
                    batch,
                    include_private=show_priv_data,
                    extra_private_keys=extra_priv,
                ),
                "parsed": parsed_slice,
                "variants": visible_variants,
                "progress": (
                    shelves.get_progress(
                        owner,
                        include_private=show_priv_data,
                        extra_private_keys=extra_priv,
                    )
                    if start == 0
                    else {}
                ),
                "private_progress": (
                    sorted(shelves.private_progress_keys(owner))
                    if (private_mode and start == 0)
                    else []
                ),
                "private_items": sorted(effective_priv_keys) if private_mode else [],
                "lib_shared": bool(request["a"].get("lib_shared")),
                "shared_items": (
                    [item[0] for item in batch if lib.is_key_shared(item[0])]
                    if is_virtual
                    else []
                ),
                "item_sources": item_sources,
                "source_errors": list(getattr(lib, "source_errors", [])),
                "busy": lib.busy,
                "errors": lib.errors,
                "folder": lib.display_name,
                "protocol": lib.protocol,
                "lib_private": include_private,
                "library_id": request["a"].get("library_id"),
                "translate_enabled": translator.get_effective_config().enabled,
            }
        )

    async def handle_refresh(request: web.Request) -> web.Response:
        lib = request["lib"]
        if not lib.busy:
            _evict_lib_caches(id(lib))
            if isinstance(lib, CompositeLibrary):
                lib.busy = True
                if hasattr(lib, "thumbs"):
                    lib.thumbs.clear()
                lib.task = asyncio.create_task(lib.scan())
            else:
                lib.busy = True
                try:
                    first = await asyncio.to_thread(lib.folder, lib.path)
                except Exception:
                    lib.busy = False
                    return fail("无法读取目录，请重新连接书库。")
                if hasattr(lib, "thumbs"):
                    lib.thumbs.clear()
                lib.task = asyncio.create_task(lib.scan(first))
        return web.json_response({})

    async def handle_image(request: web.Request) -> web.Response:
        nonlocal page_cache_bytes
        lib: Library = request["lib"]
        try:
            key = request.match_info["key"]
            if not request["a"].get("private_mode") and shelves.is_item_private(
                request["u"]["name"], key
            ):
                return fail("图片不存在。", 404)
            book = lib.books[key]
            index = int(request.match_info["n"])
            is_download = request.query.get("download") == "1" and index > 0
            variant_lang = request.query.get("variant", "").strip()[:32]
            variant_fallback = False
            if variant_lang and index > 0 and not is_download:
                priv_mode = bool(request["a"].get("private_mode"))
                is_priv_lib = bool(request["a"].get("lib_private"))
                if isinstance(lib, CompositeLibrary):
                    is_priv_item = is_priv_lib or lib.is_key_private(key)
                    is_shared_item = (not is_priv_item) and lib.is_key_shared(key)
                else:
                    is_priv_item = is_priv_lib
                    is_shared_item = (not is_priv_item) and bool(request["a"].get("lib_shared"))
                if not (is_priv_item and not priv_mode):
                    hit = variants.read_variant_page(
                        request["u"]["name"],
                        key,
                        index,
                        variant_lang,
                        private_mode=priv_mode,
                        is_shared=is_shared_item,
                    )
                    if hit is not None:
                        v_bytes, v_priv, v_mime = hit
                        v_headers = {"X-Moyu-Variant": "1"}
                        if priv_mode or v_priv:
                            v_headers["Cache-Control"] = "no-store"
                        else:
                            v_etag = f'W/"v-{key}-{index}-{len(v_bytes)}"'
                            if request.headers.get("If-None-Match") == v_etag:
                                return web.Response(
                                    status=304,
                                    headers={
                                        "ETag": v_etag,
                                        "Cache-Control": "private, max-age=86400",
                                        "X-Moyu-Variant": "1",
                                    },
                                )
                            v_headers["ETag"] = v_etag
                            v_headers["Cache-Control"] = "private, max-age=86400"
                        return web.Response(
                            body=v_bytes,
                            content_type=f"image/{v_mime}",
                            headers=v_headers,
                        )
                    variant_fallback = True
            opt = (request.query.get("opt") == "1") and not is_download
            ck = (id(lib), key, index, opt)

            def _read_and_opt() -> tuple[bytes, str]:
                try:
                    raw = lib.read_page_bytes(book, index)
                except Exception:
                    if index == 0:
                        raw = lib.read_page_bytes(book, 1)
                    else:
                        raise
                mime = detect_image_mime(raw)
                if opt:
                    return _optimize_page_image(raw, mime)
                return raw, mime

            cached = page_cache.get(ck)
            if cached is not None:
                page_cache.move_to_end(ck)
                body, mime = cached
            else:
                fut = _inflight_images.get(ck)
                if fut is None:
                    loop = asyncio.get_running_loop()
                    fut = loop.create_future()
                    _inflight_images[ck] = fut
                    try:
                        async with image_limits:
                            result = await asyncio.to_thread(_read_and_opt)
                        if len(result[0]) <= PAGE_CACHE_MAX_ITEM_BYTES:
                            prev = page_cache.pop(ck, None)
                            if prev is not None:
                                page_cache_bytes = max(0, page_cache_bytes - len(prev[0]))
                            page_cache[ck] = result
                            page_cache.move_to_end(ck)
                            page_cache_bytes += len(result[0])
                            while page_cache_bytes > PAGE_CACHE_MAX_BYTES and page_cache:
                                _, evicted = page_cache.popitem(last=False)
                                page_cache_bytes = max(0, page_cache_bytes - len(evicted[0]))
                        fut.set_result(result)
                    except Exception as exc:
                        if not fut.done():
                            fut.set_exception(exc)
                        raise
                    finally:
                        _inflight_images.pop(ck, None)
                body, mime = await asyncio.shield(fut)

            if is_download:
                fname = urllib.parse.quote(book.files[index - 1].split("/")[-1])
                return web.Response(
                    body=body,
                    content_type=f"image/{mime}",
                    headers={
                        "Content-Disposition": f"attachment; filename*=UTF-8''{fname}",
                        "Cache-Control": "no-store",
                    },
                )
            if request["a"].get("private_mode"):
                hdrs = {"Cache-Control": "no-store"}
                if variant_fallback:
                    hdrs["X-Moyu-Variant-Fallback"] = "1"
                return web.Response(
                    body=body,
                    content_type=f"image/{mime}",
                    headers=hdrs,
                )
            etag = f'W/"i-{key}-{index}-{"o" if opt else "r"}-{len(body)}"'
            if request.headers.get("If-None-Match") == etag:
                hdrs = {"ETag": etag, "Cache-Control": "private, max-age=86400"}
                if variant_fallback:
                    hdrs["X-Moyu-Variant-Fallback"] = "1"
                return web.Response(status=304, headers=hdrs)
            hdrs = {"ETag": etag, "Cache-Control": "private, max-age=86400"}
            if variant_fallback:
                hdrs["X-Moyu-Variant-Fallback"] = "1"
            return web.Response(
                body=body,
                content_type=f"image/{mime}",
                headers=hdrs,
            )
        except Exception:
            return fail("图片读取失败", 404)

    async def handle_download(request: web.Request) -> web.Response:
        lib: Library = request["lib"]
        kind = request.match_info["kind"]
        key = request.match_info["key"]
        if not request["a"].get("private_mode") and shelves.is_item_private(
            request["u"]["name"], key
        ):
            return fail("文件不存在。", 404)
        try:
            if kind == "doc":
                target = lib.docs.get(key)
                if not target:
                    return fail("文档不存在。", 404)
                max_bytes = cfg.max_doc_bytes
            elif kind == "book":
                book = lib.books.get(key)
                if not book:
                    return fail("漫画不存在。", 404)
                max_bytes = cfg.max_archive_bytes
                want_cbz = request.query.get("format", "").strip().lower() == "cbz"
                ext = (
                    ("." + book.path.rsplit(".", 1)[1].lower())
                    if book.kind == "archive" and "." in book.path
                    else ""
                )
                if book.kind == "folder" or (want_cbz and ext not in (".zip", ".cbz")):
                    try:
                        tmp_cbz = await asyncio.to_thread(
                            _pack_book_to_cbz, lib, book, max_bytes
                        )
                    except ValueError as exc:
                        return fail(str(exc), 413)
                    raw_name = lib.backend_for(key).basename(book.path)
                    stem = re.sub(
                        r"\.(?:zip|cbz|rar|cbr|7z|cb7)$", "", raw_name, flags=re.IGNORECASE
                    )
                    cbz_name = urllib.parse.quote(f"{stem or key}.cbz")
                    resp = web.StreamResponse(
                        headers={
                            "Content-Type": "application/vnd.comicbook+zip",
                            "Content-Disposition": f"attachment; filename*=UTF-8''{cbz_name}",
                            "Content-Length": str(tmp_cbz.stat().st_size),
                            "Cache-Control": "no-store",
                        }
                    )
                    await resp.prepare(request)
                    try:
                        with tmp_cbz.open("rb") as fh:
                            while True:
                                chunk = fh.read(256 * 1024)
                                if not chunk:
                                    break
                                await resp.write(chunk)
                        await resp.write_eof()
                    finally:
                        tmp_cbz.unlink(missing_ok=True)
                    return resp
                target = book.path
            else:
                return fail("不支持的下载类型。", 400)

            backend = lib.backend_for(key)
            filename = urllib.parse.quote(backend.basename(target))
            dl_headers = {
                "Content-Disposition": f"attachment; filename*=UTF-8''{filename}",
                "Cache-Control": "no-store",
            }
            if isinstance(backend, LocalBackend):
                local_path = await asyncio.to_thread(backend.local_file_path, target)
                st_size = local_path.stat().st_size
                if st_size > max_bytes:
                    return fail(f"文件超过 {max_bytes // (1024 * 1024)} MiB。", 413)
                return web.FileResponse(local_path, headers=dl_headers)
            data = await asyncio.to_thread(backend.read_bytes, target, max_bytes)
            return web.Response(
                body=data,
                content_type="application/octet-stream",
                headers=dl_headers,
            )
        except Exception:
            return fail("文件下载失败。", 404)

    async def handle_upload(request: web.Request) -> web.Response:
        if not (request["u"]["admin"] or request["u"]["editor"]):
            return fail("此账号没有上传权限。", 403)
        lib = request["lib"]
        is_virtual = str(request["a"].get("library_id") or "").startswith("virtual:")
        if isinstance(lib, CompositeLibrary) and is_virtual:
            return fail("聚合视图不支持直接上传，请先在左侧切换到具体书库再上传。", 400)
        target_lib = lib.sources[0][2] if isinstance(lib, CompositeLibrary) else lib
        try:
            reader = await request.multipart()
            part = await reader.next()
            if part is None or not part.filename:
                return fail("请选择要上传的文件。", 400)
            filename = part.filename.replace("\\", "/").split("/")[-1].strip()
            if (
                not filename
                or len(filename) > 200
                or filename.startswith((".", " "))
                or filename.endswith((".", " "))
                or any(ch in filename for ch in ':*?"<>|')
                or any(ord(ch) < 32 for ch in filename)
                or "." not in filename
            ):
                return fail("无效的文件名。", 400)
            ext = "." + filename.rsplit(".", 1)[1].lower()
            if ext not in ALLOWED_UPLOAD_EXTS:
                return fail("不支持的文件类型。", 400)

            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = await part.read_chunk(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > cfg.max_upload_bytes:
                    return fail(
                        f"上传文件超过 {cfg.max_upload_bytes // (1024 * 1024)} MiB 上限。",
                        413,
                    )
                chunks.append(chunk)
            data = b"".join(chunks)
            if not data:
                return fail("不能上传空文件。", 400)

            dest = target_lib.backend.join(target_lib.path, filename)
            await asyncio.to_thread(
                target_lib.backend.write_new_file, dest, data, cfg.max_upload_bytes
            )
            db.add_audit(
                request["u"]["name"],
                request.get("client_ip", ""),
                "file_uploaded",
                "" if request["a"].get("lib_private") else filename,
            )
            if not lib.busy:
                lib.busy = True
                if isinstance(lib, CompositeLibrary):
                    lib.task = asyncio.create_task(lib.scan())
                else:
                    try:
                        first = await asyncio.to_thread(lib.folder, lib.path)
                    except Exception:
                        lib.busy = False
                    else:
                        lib.task = asyncio.create_task(lib.scan(first))
            return web.json_response({"ok": True, "filename": filename, "size": total})
        except FileExistsError:
            return fail("同名文件已存在。", 409)
        except ValueError as exc:
            return fail(str(exc), 400)
        except Exception as exc:
            logger.warning("Upload failed: %s", type(exc).__name__)
            return fail("上传失败，请检查存储写入权限。", 422)

    async def handle_local_browse(request: web.Request) -> web.Response:
        eff_roots, _ = effective_user_local_roots(request["u"], cfg, db)
        if not eff_roots:
            return fail("当前账号没有可用的本地目录权限。", 403)
        raw_path = request.query.get("path", "").strip()
        if not raw_path:
            raw_path = str(eff_roots[0])
        try:
            listing = await asyncio.to_thread(
                list_local_subdirs, raw_path, cfg, eff_roots
            )
            return web.json_response(listing)
        except ValueError as exc:
            return fail(str(exc), 400)
        except Exception:
            return fail("无法读取本地目录。", 422)

    async def handle_local_mkdir(request: web.Request) -> web.Response:
        if not (request["u"]["admin"] or request["u"]["editor"]):
            return fail("此账号没有新建目录权限。", 403)
        eff_roots, _ = effective_user_local_roots(request["u"], cfg, db)
        if not eff_roots:
            return fail("当前账号没有可用的本地目录权限。", 403)
        try:
            payload = await request.json()
            if not isinstance(payload, dict):
                raise ValueError("请求体必须是有效的 JSON 对象。")
            parent = str(payload.get("parent", "")).strip()
            name = str(payload.get("name", "")).strip()
            created = await asyncio.to_thread(
                create_local_subdir, parent, name, cfg, eff_roots
            )
            db.add_audit(
                request["u"]["name"],
                request.get("client_ip", ""),
                "local_mkdir",
                "" if request["a"].get("lib_private") else str(created),
            )
            return web.json_response({"ok": True, "path": str(created), "name": created.name})
        except FileExistsError:
            return fail("同名目录已存在。", 409)
        except ValueError as exc:
            return fail(str(exc), 400)
        except Exception:
            return fail("创建目录失败，请检查挂载目录写入权限。", 422)

    async def reap_sessions(_app: web.Application) -> AsyncIterator[None]:
        async def _loop() -> None:
            while True:
                await asyncio.sleep(60)
                now = time.time()
                mono = time.monotonic()
                for token, session in list(accounts.logins.items()):
                    if session["until"] < now:
                        if session.get("lib"):
                            _evict_lib_caches(id(session["lib"]))
                        accounts.revoke_session(token)
                    elif session.get("lib") and mono - session["lib"].last > cfg.idle_timeout_sec:
                        idle_lib = session.pop("lib")
                        _evict_lib_caches(id(idle_lib))
                        await asyncio.to_thread(idle_lib.disconnect)
                accounts.prune_rate_limits(now)
                stale_ips = [
                    ip for ip, stamps in attempts.items() if not any(mono - t < 60 for t in stamps)
                ]
                for ip in stale_ips:
                    attempts.pop(ip, None)
                translator.maybe_unload_idle_models()

        job = asyncio.create_task(_loop())
        try:
            yield
        finally:
            job.cancel()
            try:
                await job
            except asyncio.CancelledError:
                pass
            for token in list(accounts.logins):
                session = accounts.logins.pop(token, None)
                if session and session.get("lib"):
                    lib_obj = session["lib"]
                    _evict_lib_caches(id(lib_obj))
                    await asyncio.to_thread(lib_obj.disconnect)
            await variants.close()
            await translator.close()
            db.close()

    max_req = max(12 * 1024 * 1024, cfg.max_upload_bytes + 2 * 1024 * 1024)
    app = web.Application(middlewares=[guard], client_max_size=max_req)
    app[CONFIG_KEY] = cfg
    app[DB_KEY] = db
    app[ACCOUNTS_KEY] = accounts
    app[LIBRARY_SOURCES_KEY] = library_sources
    app[SHELVES_KEY] = shelves
    app[DOCUMENTS_KEY] = documents
    app[TRANSLATOR_KEY] = translator
    app[SYSCONFIG_KEY] = sysconfig
    app[VARIANTS_KEY] = variants
    app.cleanup_ctx.append(reap_sessions)

    app.router.add_get("/health", health)
    for path in ("/", "/style.css", "/app.js", "/manifest.json", "/icon.svg", "/sw.js"):
        app.router.add_get(path, handle_static)

    app.add_routes(
        [
            web.post("/connect", handle_connect),
            web.post("/logout", handle_logout),
            web.get("/books", handle_books),
            web.post("/refresh", handle_refresh),
            web.get(r"/image/{key}/{n:\d+}", handle_image),
            web.post("/shelves", shelves.handle_update),
            web.post("/progress", shelves.handle_progress),
            web.get("/bookmarks/{key}", shelves.handle_bookmarks),
            web.post("/bookmarks/{key}", shelves.handle_bookmarks),
            web.get(r"/thumb/{key}/{page:\d+}", shelves.handle_thumb),
            web.get("/translate/config", translator.handle_config),
            web.post("/translate/config", translator.handle_config),
            web.get("/translate/models", translator.handle_models_status),
            web.post("/translate/models/download", translator.handle_models_download),
            web.post("/translate/models/delete", translator.handle_models_delete),
            web.get("/translate/fonts", translator.handle_fonts_list),
            web.post("/translate/fonts/upload", translator.handle_fonts_upload),
            web.post("/translate/fonts/delete", translator.handle_fonts_delete),
            web.get("/variants/jobs", variants.handle_list_jobs),
            web.get("/variants/{key}", variants.handle_book_variants),
            web.post("/variants/{key}/start", variants.handle_start),
            web.post("/variants/{key}/upload", variants.handle_upload),
            web.post("/variants/{key}/pause", variants.handle_pause),
            web.post("/variants/{key}/delete", variants.handle_delete),
            web.get(r"/variants/{key}/{page:\d+}/blocks", variants.handle_page_blocks),
            web.post(r"/variants/{key}/{page:\d+}/rebake", variants.handle_rebake_page),
            web.get("/variants/{key}/export", variants.handle_export),
            web.get("/system/config", sysconfig.handle_config),
            web.post("/system/config", sysconfig.handle_config),
            web.post(r"/translate/{key}/{page:\d+}", translator.handle_translate),
            web.post(r"/translate/{key}/{page:\d+}/save", translator.handle_save_blocks),
            web.get("/sessions", accounts.handle_sessions),
            web.post("/sessions", accounts.handle_sessions),
            web.get("/audit", accounts.handle_audit),
            web.get("/profile/export", shelves.handle_export),
            web.post("/profile/import", shelves.handle_import),
            web.get("/libraries", library_sources.handle_list),
            web.post("/libraries", library_sources.handle_create),
            web.post("/libraries/delete", library_sources.handle_delete),
            web.post("/libraries/{id}/sources", library_sources.handle_add_source),
            web.post("/libraries/{id}/sources/delete", library_sources.handle_delete_source),
            web.post("/libraries/{id}/sources/mkdir", library_sources.handle_mkdir_source),
            web.post("/private-password", accounts.handle_private_password),
            web.post("/private-items", shelves.handle_private_items),
            web.get("/local/browse", handle_local_browse),
            web.post("/local/mkdir", handle_local_mkdir),
            web.get("/download/{kind}/{key}", handle_download),
            web.post("/upload", handle_upload),
            web.post("/signin", accounts.handle_signin),
            web.get("/me", accounts.handle_account),
            web.get("/doc/{key}", documents.handle_document),
            web.post("/doc/{key}", documents.handle_document),
            web.get("/doc/{key}/asset", documents.handle_epub_asset),
            web.get("/doc/{key}/search", documents.handle_pdf_search),
            web.get("/doc/{key}/backups", documents.handle_backups),
            web.post("/doc/{key}/backups", documents.handle_backups),
            web.get(r"/doc/{key}/{page:\d+}", documents.handle_document),
        ]
    )
    for endpoint in ("admin", "forget", "password", "exit"):
        app.router.add_post(f"/{endpoint}", accounts.handle_account)

    return app


def run(config: Config | None = None) -> None:
    """Configure logging, SMB, TLS, and run the aiohttp server."""
    cfg = config or Config.from_env()
    logging.basicConfig(
        level=cfg.log_level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    configure_smb()
    app = create_app(cfg)

    ssl_ctx: ssl.SSLContext | None = None
    if cfg.tls_enabled:
        ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ssl_ctx.load_cert_chain(str(cfg.cert_file), str(cfg.key_file))
        logger.info("Starting Moyu server on https://%s:%s", cfg.host, cfg.port)
    else:
        logger.info("Starting Moyu server on http://%s:%s (TLS disabled)", cfg.host, cfg.port)

    web.run_app(app, host=cfg.host, port=cfg.port, ssl_context=ssl_ctx, access_log=None)


if __name__ == "__main__":
    run()
