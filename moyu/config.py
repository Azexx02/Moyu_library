"""Environment-driven runtime configuration and network helpers."""

from __future__ import annotations

import ipaddress
import os
from dataclasses import dataclass, field
from pathlib import Path

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

DEFAULT_CLIENT_NETS = ""
DEFAULT_NAS_NETS = "10.0.0.0/8,172.16.0.0/12,192.168.0.0/16"


def _parse_bool(value: str | None, default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    lowered = value.strip().lower()
    if lowered in ("1", "true", "yes", "on"):
        return True
    if lowered in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"Invalid boolean value: {value!r}")


def _parse_int(value: str | None, default: int) -> int:
    if value is None or value.strip() == "":
        return default
    return int(value.strip())


def _parse_networks(raw: str) -> tuple[IPNetwork, ...]:
    nets: list[IPNetwork] = []
    for item in raw.split(","):
        token = item.strip()
        if not token:
            continue
        nets.append(ipaddress.ip_network(token, strict=False))
    if not nets:
        raise ValueError("At least one CIDR network must be configured")
    return tuple(nets)


def _parse_optional_networks(raw: str) -> tuple[IPNetwork, ...]:
    if not raw.strip():
        return ()
    return _parse_networks(raw)


def _parse_list(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return ()
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def _parse_local_roots(
    raw: str | None,
) -> tuple[tuple[Path, ...], tuple[tuple[str, Path], ...]]:
    """Parse ``MOYU_LOCAL_ROOTS`` supporting optional ``label=path`` syntax."""
    if not raw:
        return (), ()
    roots: list[Path] = []
    labeled: list[tuple[str, Path]] = []
    for item in raw.split(","):
        token = item.strip()
        if not token:
            continue
        if "=" in token:
            left, right = token.split("=", 1)
            label = left.strip()
            path_str = right.strip()
            if label and path_str and "/" not in label and "\\" not in label:
                path_obj = Path(path_str)
                roots.append(path_obj)
                labeled.append((label, path_obj))
                continue
        path_obj = Path(token)
        roots.append(path_obj)
        labeled.append((token, path_obj))
    return tuple(roots), tuple(labeled)


def normalize_ip(raw: str) -> IPAddress:
    """Parse an IP string and unwrap IPv4-mapped IPv6 addresses."""
    addr = ipaddress.ip_address(raw.strip())
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def is_ip_allowed(ip: IPAddress, nets: tuple[IPNetwork, ...]) -> bool:
    """Return True if *ip* falls within any network in *nets*."""
    return any(ip.version == net.version and ip in net for net in nets)


def is_loopback(ip: IPAddress) -> bool:
    """Return True if *ip* is a loopback address."""
    return ip.is_loopback


def is_private_or_loopback(ip: IPAddress) -> bool:
    """Return True if *ip* is a private, loopback, or link-local address."""
    return bool(ip.is_private or ip.is_loopback or ip.is_link_local)


@dataclass(frozen=True)
class Config:
    """Immutable application configuration loaded from environment variables."""

    host: str = "0.0.0.0"
    port: int = 8443
    allowed_client_nets: tuple[IPNetwork, ...] = ()
    allowed_nas_nets: tuple[IPNetwork, ...] = field(
        default_factory=lambda: _parse_networks(DEFAULT_NAS_NETS)
    )
    allowed_hosts: tuple[str, ...] = ()
    local_roots: tuple[Path, ...] = ()
    local_root_labels: tuple[tuple[str, Path], ...] = ()
    default_user_local_roots: str = "none"
    allow_public_webdav: bool = False
    webdav_verify_tls: bool = True
    state_dir: Path = Path("state")
    tls_enabled: bool = False
    cert_file: Path = Path("state/certs/cert.pem")
    key_file: Path = Path("state/certs/key.pem")
    cert_sans: tuple[str, ...] = ()
    trust_proxy: bool = True
    cookie_secure: bool = False
    cookie_secure_mode: str = "auto"
    office_socket: str = "/run/moyu-office/convert"
    log_level: str = "INFO"
    max_connections: int = 24
    idle_timeout_sec: int = 28800
    max_image_bytes: int = 48 * 1024 * 1024
    max_doc_bytes: int = 32 * 1024 * 1024
    max_txt_bytes: int = 3 * 1024 * 1024
    max_archive_bytes: int = 256 * 1024 * 1024
    max_upload_bytes: int = 64 * 1024 * 1024
    translate_engine: str = "onnx"
    translate_ocr_engine: str = "onnx"
    translate_onnx_mode: str = "auto"
    translate_charspot_tier: str = "auto"
    translate_hf_endpoint: str = ""
    builtin_models_dir: Path | None = None
    builtin_fonts_dir: Path | None = None
    translate_mt_provider: str = "deeplx"
    translate_mt_base: str = ""
    translate_mt_key: str = ""
    translate_mt_app_id: str = ""
    translate_manga_base: str = ""
    translate_api_base: str = ""
    translate_api_key: str = ""
    translate_model: str = "gpt-4o-mini"
    translate_target_lang: str = "简体中文"

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Config:
        """Build a Config instance from *env* (defaults to ``os.environ``)."""
        src = os.environ if env is None else env

        host = src.get("MOYU_HOST", "0.0.0.0").strip() or "0.0.0.0"
        port = _parse_int(src.get("MOYU_PORT"), 8443)
        if not 1 <= port <= 65535:
            raise ValueError(f"MOYU_PORT out of range: {port}")

        lan_fallback = src.get("MOYU_LAN", "").strip()
        raw_client = src.get("MOYU_ALLOWED_CLIENT_NETS", "").strip()
        raw_nas = src.get("MOYU_ALLOWED_NAS_NETS", "").strip()

        client_nets = _parse_optional_networks(raw_client or lan_fallback or DEFAULT_CLIENT_NETS)
        nas_nets = _parse_networks(raw_nas or lan_fallback or DEFAULT_NAS_NETS)

        allowed_hosts = _parse_list(src.get("MOYU_ALLOWED_HOSTS"))
        local_roots, local_root_labels = _parse_local_roots(src.get("MOYU_LOCAL_ROOTS"))
        default_user_local_roots = (
            src.get("MOYU_DEFAULT_USER_LOCAL_ROOTS", "none").strip() or "none"
        )
        allow_public_webdav = _parse_bool(src.get("MOYU_ALLOW_PUBLIC_WEBDAV"), False)
        webdav_verify_tls = _parse_bool(src.get("MOYU_WEBDAV_VERIFY_TLS"), True)

        state_raw = src.get("MOYU_STATE_DIR") or src.get("STATE_DIRECTORY") or "state"
        state_dir = Path(state_raw)

        tls_enabled = _parse_bool(src.get("MOYU_TLS_ENABLED"), False)
        cert_raw = src.get("MOYU_CERT_FILE", "").strip()
        key_raw = src.get("MOYU_KEY_FILE", "").strip()
        cert_file = Path(cert_raw) if cert_raw else state_dir / "certs" / "cert.pem"
        key_file = Path(key_raw) if key_raw else state_dir / "certs" / "key.pem"
        cert_sans = _parse_list(src.get("MOYU_CERT_SANS"))

        trust_proxy = _parse_bool(src.get("MOYU_TRUST_PROXY"), True)
        raw_cookie_secure = src.get("MOYU_COOKIE_SECURE", "").strip()
        if raw_cookie_secure == "":
            cookie_secure_mode = "auto"
            cookie_secure = tls_enabled
        else:
            cookie_secure = _parse_bool(raw_cookie_secure, False)
            cookie_secure_mode = "true" if cookie_secure else "false"

        office_socket = (
            src.get("MOYU_OFFICE_SOCKET", "/run/moyu-office/convert").strip()
            or "/run/moyu-office/convert"
        )
        log_level = (src.get("MOYU_LOG_LEVEL", "INFO").strip() or "INFO").upper()

        return cls(
            host=host,
            port=port,
            allowed_client_nets=client_nets,
            allowed_nas_nets=nas_nets,
            allowed_hosts=allowed_hosts,
            local_roots=local_roots,
            local_root_labels=local_root_labels,
            default_user_local_roots=default_user_local_roots,
            allow_public_webdav=allow_public_webdav,
            webdav_verify_tls=webdav_verify_tls,
            state_dir=state_dir,
            tls_enabled=tls_enabled,
            cert_file=cert_file,
            key_file=key_file,
            cert_sans=cert_sans,
            trust_proxy=trust_proxy,
            cookie_secure=cookie_secure,
            cookie_secure_mode=cookie_secure_mode,
            office_socket=office_socket,
            log_level=log_level,
            max_connections=_parse_int(src.get("MOYU_MAX_CONNECTIONS"), 24),
            idle_timeout_sec=_parse_int(src.get("MOYU_IDLE_TIMEOUT_SEC"), 28800),
            max_image_bytes=_parse_int(
                src.get("MOYU_MAX_IMAGE_BYTES"), 48 * 1024 * 1024
            ),
            max_doc_bytes=_parse_int(src.get("MOYU_MAX_DOC_BYTES"), 32 * 1024 * 1024),
            max_txt_bytes=_parse_int(src.get("MOYU_MAX_TXT_BYTES"), 3 * 1024 * 1024),
            max_archive_bytes=_parse_int(
                src.get("MOYU_MAX_ARCHIVE_BYTES"), 256 * 1024 * 1024
            ),
            max_upload_bytes=_parse_int(
                src.get("MOYU_MAX_UPLOAD_BYTES"), 64 * 1024 * 1024
            ),
            translate_engine=(
                src.get("MOYU_TRANSLATE_ENGINE", "onnx").strip().lower() or "onnx"
            ),
            translate_ocr_engine=(
                src.get("MOYU_TRANSLATE_OCR_ENGINE", "").strip().lower()
            ),
            translate_onnx_mode=(
                src.get("MOYU_TRANSLATE_ONNX_MODE", "auto").strip().lower() or "auto"
            ),
            translate_charspot_tier=(
                src.get("MOYU_TRANSLATE_CHARSPOT_TIER", "auto").strip().lower() or "auto"
            ),
            translate_hf_endpoint=src.get("MOYU_TRANSLATE_HF_ENDPOINT", "").strip(),
            builtin_models_dir=(
                Path(src["MOYU_BUILTIN_MODELS_DIR"].strip())
                if src.get("MOYU_BUILTIN_MODELS_DIR", "").strip()
                else None
            ),
            builtin_fonts_dir=(
                Path(src["MOYU_BUILTIN_FONTS_DIR"].strip())
                if src.get("MOYU_BUILTIN_FONTS_DIR", "").strip()
                else None
            ),
            translate_mt_provider=(
                src.get("MOYU_TRANSLATE_MT_PROVIDER", "deeplx").strip().lower()
                or "deeplx"
            ),
            translate_mt_base=src.get("MOYU_TRANSLATE_MT_BASE", "").strip(),
            translate_mt_key=src.get("MOYU_TRANSLATE_MT_KEY", "").strip(),
            translate_mt_app_id=src.get("MOYU_TRANSLATE_MT_APP_ID", "").strip(),
            translate_manga_base=src.get("MOYU_TRANSLATE_MANGA_BASE", "").strip(),
            translate_api_base=src.get("MOYU_TRANSLATE_API_BASE", "").strip(),
            translate_api_key=src.get("MOYU_TRANSLATE_API_KEY", "").strip(),
            translate_model=(
                src.get("MOYU_TRANSLATE_MODEL", "gpt-4o-mini").strip() or "gpt-4o-mini"
            ),
            translate_target_lang=(
                src.get("MOYU_TRANSLATE_TARGET_LANG", "简体中文").strip() or "简体中文"
            ),
        )

    def nas_network_hint(self) -> str:
        """Return a human-readable hint of allowed NAS networks."""
        return ", ".join(str(net) for net in self.allowed_nas_nets)
