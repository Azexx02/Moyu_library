"""Container and CLI entrypoint supporting server, office, all, reset-password, and healthchecks."""

from __future__ import annotations

import datetime
import getpass
import ipaddress
import logging
import os
import secrets
import signal
import ssl
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from moyu.config import Config

logger = logging.getLogger("moyu.entrypoint")


def _safe_chmod(path: Path, mode: int) -> None:
    if os.name == "posix":
        try:
            path.chmod(mode)
        except OSError:
            pass


def ensure_tls_cert(config: Config) -> bool:
    """Generate a self-signed EC P-256 TLS certificate if missing."""
    if not config.tls_enabled:
        return False
    if config.cert_file.exists() and config.key_file.exists():
        return False

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    config.cert_file.parent.mkdir(parents=True, exist_ok=True)
    config.key_file.parent.mkdir(parents=True, exist_ok=True)

    private_key = ec.generate_private_key(ec.SECP256R1())
    cn_value = config.host if config.host not in ("0.0.0.0", "::", "") else "moyu"
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn_value)])

    san_entries: list[x509.GeneralName] = []
    seen: set[str] = set()

    def _add_san(entry: str) -> None:
        token = entry.strip()
        if not token or token in seen:
            return
        seen.add(token)
        try:
            san_entries.append(x509.IPAddress(ipaddress.ip_address(token)))
        except ValueError:
            san_entries.append(x509.DNSName(token))

    _add_san("localhost")
    _add_san("127.0.0.1")
    if config.host not in ("0.0.0.0", "::", ""):
        _add_san(config.host)
    for extra in config.cert_sans:
        _add_san(extra)

    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=730))
        .add_extension(x509.SubjectAlternativeName(san_entries), critical=False)
        .sign(private_key, hashes.SHA256())
    )

    config.key_file.write_bytes(
        private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    _safe_chmod(config.key_file, 0o600)

    config.cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    _safe_chmod(config.cert_file, 0o644)

    fingerprint = cert.fingerprint(hashes.SHA256()).hex(":").upper()
    logger.info("Generated self-signed TLS certificate: %s", config.cert_file)
    logger.info("SHA-256 Fingerprint: %s", fingerprint)
    return True


def _ensure_default_admin_dir(config: Config) -> None:
    """Best-effort create <root>/admin/default when using a single unlabelled local root."""
    if len(config.local_roots) != 1:
        return
    labels = config.local_root_labels
    if labels and labels[0][0] != str(labels[0][1]):
        return
    root = config.local_roots[0]
    try:
        if root.is_dir():
            (root / "admin" / "default").mkdir(parents=True, exist_ok=True)
    except OSError:
        pass


def ensure_admin(config: Config) -> str | None:
    """Ensure the admin account exists in SQLite."""
    from moyu.accounts import AccountService
    from moyu.db import Database

    _ensure_default_admin_dir(config)
    db = Database(config.state_dir)
    try:
        accounts = AccountService(db, config)
        if accounts.get_user("admin"):
            logger.info("Existing admin account found in database; keeping stored credentials.")
            return None

        env_pw = os.environ.get("MOYU_ADMIN_PASSWORD", "")
        if accounts.bootstrap_admin(env_pw):
            logger.info("Initialized admin account from configuration.")
            return None

        generated = secrets.token_urlsafe(12)
        accounts.create_user("admin", generated, admin=True, editor=True)
        logger.warning("=" * 64)
        logger.warning("No admin password configured; created initial admin account.")
        logger.warning("Username: admin")
        logger.warning("Initial Password: %s", generated)
        logger.warning("Please sign in and change this password immediately.")
        logger.warning("=" * 64)
        return generated
    finally:
        db.close()


def _reset_password(config: Config, rest: list[str]) -> int:
    if not rest or rest[0].startswith("-"):
        print(
            "用法: python -m moyu.entrypoint reset-password <username> [--password <new_pw>]",
            file=sys.stderr,
        )
        return 2
    username = rest[0].strip()
    new_pw: str | None = None
    if len(rest) >= 3 and rest[1] == "--password":
        new_pw = rest[2]
    elif len(rest) > 1:
        print("参数无效。", file=sys.stderr)
        return 2

    if new_pw is None:
        first = getpass.getpass(f"设置 {username} 的新密码（1 至 256 字符）: ")
        second = getpass.getpass("请再次输入新密码: ")
        if first != second:
            print("两次输入的密码不一致。", file=sys.stderr)
            return 1
        new_pw = first

    from moyu.accounts import AccountService
    from moyu.db import Database

    db = Database(config.state_dir)
    try:
        accounts = AccountService(db, config)
        accounts.reset_password_cli(username, new_pw)
        print(f"已重置账号 {username} 的密码，并清除其保存的 NAS 密码。请重启服务以注销旧会话。")
        return 0
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        db.close()


def _healthcheck_web(config: Config) -> int:
    scheme = "https" if config.tls_enabled else "http"
    url = f"{scheme}://127.0.0.1:{config.port}/health"
    ctx = None
    if config.tls_enabled:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    try:
        with urllib.request.urlopen(url, timeout=3, context=ctx) as resp:
            return 0 if resp.status == 200 else 1
    except Exception:
        return 1


def _healthcheck_office(config: Config) -> int:
    from moyu.convert import ping_office

    return 0 if ping_office(config.office_socket) else 1


def _run_all(config: Config) -> int:
    from moyu.convert import ping_office
    from moyu.server import run as run_server

    ensure_admin(config)
    ensure_tls_cert(config)

    office_proc = subprocess.Popen([sys.executable, "-m", "moyu.convert"])

    def _terminate_child(_signum: int, _frame: object) -> None:
        if office_proc.poll() is None:
            office_proc.terminate()
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _terminate_child)
    signal.signal(signal.SIGINT, _terminate_child)

    try:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if ping_office(config.office_socket, timeout=0.5):
                break
            if office_proc.poll() is not None:
                logger.error("Office conversion daemon exited prematurely.")
                return 1
            time.sleep(0.2)
        run_server(config)
        return 0
    finally:
        if office_proc.poll() is None:
            office_proc.terminate()
            try:
                office_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                office_proc.kill()


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    mode = (args[0] if args else os.environ.get("MOYU_MODE", "server")).strip().lower()

    config = Config.from_env()
    logging.basicConfig(
        level=config.log_level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    if mode == "reset-password":
        return _reset_password(config, args[1:])
    if mode == "healthcheck-web":
        return _healthcheck_web(config)
    if mode == "healthcheck-office":
        return _healthcheck_office(config)
    if mode == "office":
        from moyu.convert import run_server as run_office

        run_office(config.office_socket)
        return 0
    if mode == "server":
        from moyu.server import run as run_server

        ensure_admin(config)
        ensure_tls_cert(config)
        run_server(config)
        return 0
    if mode == "all":
        return _run_all(config)

    logger.error(
        "Unknown mode: %s (expected server, office, all, reset-password, healthcheck-web, healthcheck-office)",
        mode,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
