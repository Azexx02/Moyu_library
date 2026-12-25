"""Standalone LibreOffice conversion daemon and Unix-socket client.

IMPORTANT: This module uses the Python standard library ONLY so that it can
run isolated in ``moyu-office.service`` (system Python) and in the slim
``office`` Docker target without installing any pip packages.
"""

from __future__ import annotations

import logging
import os
import shutil
import signal
import socket
import subprocess
import tempfile
from pathlib import Path

logger = logging.getLogger("moyu.convert")

ALLOWED_CONVERSIONS = frozenset({("doc", "docx"), ("docx", "pdf"), ("docx", "doc")})
MAX_OUTPUT_BYTES = 64 * 1024 * 1024
DEFAULT_SOCKET_PATH = "/run/moyu-office/convert"


def get_socket_path(socket_path: str | None = None) -> str:
    """Resolve the configured Unix-domain socket path."""
    if socket_path:
        return socket_path
    return os.environ.get("MOYU_OFFICE_SOCKET", DEFAULT_SOCKET_PATH)


def find_libreoffice() -> str:
    """Locate the LibreOffice binary on PATH."""
    for candidate in ("libreoffice", "soffice"):
        found = shutil.which(candidate)
        if found:
            return found
    raise FileNotFoundError("LibreOffice executable not found (tried libreoffice, soffice)")


def convert(data: bytes, source: str, dest: str) -> bytes:
    """Convert document bytes from *source* format to *dest* using LibreOffice."""
    if (source, dest) not in ALLOWED_CONVERSIONS:
        raise ValueError(f"Unsupported conversion: {source} -> {dest}")
    executable = find_libreoffice()
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        src_file = tmp_path / f"source.{source}"
        dst_file = tmp_path / f"source.{dest}"
        src_file.write_bytes(data)
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": tmp,
            "LANG": "C.UTF-8",
            "SAL_USE_VCLPLUGIN": "svp",
        }
        subprocess.run(
            [
                executable,
                f"-env:UserInstallation={(tmp_path / 'profile').as_uri()}",
                "--headless",
                "--norestore",
                "--convert-to",
                dest,
                "--outdir",
                tmp,
                str(src_file),
            ],
            cwd=tmp,
            env=env,
            capture_output=True,
            timeout=40,
            check=True,
        )
        if dst_file.stat().st_size > MAX_OUTPUT_BYTES:
            raise ValueError("Converted document exceeds size limit")
        return dst_file.read_bytes()


def office(
    data: bytes, source: str, dest: str, socket_path: str | None = None
) -> bytes:
    """Send a conversion request to the isolated office daemon over Unix socket."""
    target = get_socket_path(socket_path)
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(50)
        client.connect(target)
        client.sendall(f"{source} {dest}\n".encode() + data)
        client.shutdown(socket.SHUT_WR)
        with client.makefile("rb") as stream:
            out = stream.read(MAX_OUTPUT_BYTES + 1)
    if not out or len(out) > MAX_OUTPUT_BYTES:
        raise RuntimeError("conversion failed")
    return out


def ping_office(socket_path: str | None = None, timeout: float = 2.0) -> bool:
    """Healthcheck probe returning True when the office daemon replies PONG."""
    target = get_socket_path(socket_path)
    try:
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(timeout)
            client.connect(target)
            client.sendall(b"PING\n")
            client.shutdown(socket.SHUT_WR)
            with client.makefile("rb") as stream:
                return stream.readline(16) == b"PONG\n"
    except OSError:
        return False


def _handle_client(conn: socket.socket) -> None:
    conn.settimeout(50)
    stream = conn.makefile("rb")
    try:
        header = stream.readline(40)
        if not header:
            return
        if header.strip() == b"PING":
            conn.sendall(b"PONG\n")
            return
        source, dest = header.decode().split()
        payload = stream.read(MAX_OUTPUT_BYTES + 1)
        if len(payload) > MAX_OUTPUT_BYTES:
            raise ValueError("Input payload exceeds size limit")
        result = convert(payload, source, dest)
        conn.sendall(result)
    except Exception as exc:
        logger.warning("Conversion request failed: %s", type(exc).__name__)
    finally:
        stream.close()


def run_server(socket_path: str | None = None) -> None:
    """Run the Unix-socket LibreOffice conversion server until signaled."""
    logging.basicConfig(
        level=os.environ.get("MOYU_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    target = Path(get_socket_path(socket_path))
    target.parent.mkdir(parents=True, exist_ok=True)
    target.unlink(missing_ok=True)

    stopping = False

    def _on_signal(signum: int, _frame: object) -> None:
        nonlocal stopping
        logger.info("Received signal %s, shutting down office daemon", signum)
        stopping = True

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind(str(target))
        os.chmod(target, 0o660)
        sock.listen(4)
        sock.settimeout(1.0)
        logger.info("Office conversion daemon listening on %s", target)
        try:
            while not stopping:
                try:
                    conn, _ = sock.accept()
                except TimeoutError:
                    continue
                except OSError:
                    if stopping:
                        break
                    raise
                with conn:
                    _handle_client(conn)
        finally:
            target.unlink(missing_ok=True)
            logger.info("Office conversion daemon stopped")


if __name__ == "__main__":
    run_server()
