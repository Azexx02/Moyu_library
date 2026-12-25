"""Fresh bare-metal Ubuntu 24.04 systemd installation script.

Usage:
    python3 deploy/systemd/install.py --check
    sudo /usr/bin/python3 deploy/systemd/install.py <LAN_IPv4>
"""

from __future__ import annotations

import getpass
import hashlib
import ipaddress
import os
import platform
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
DEPLOY_DIR = Path(__file__).resolve().parent
APP_DIR = Path("/opt/moyu")
STATE_DIR = Path("/var/lib/moyu")
ENV_DIR = Path("/etc/moyu")
ENV_FILE = ENV_DIR / "moyu.env"
UNITS_DIR = Path("/etc/systemd/system")
WORKER_PATH = Path("/usr/local/lib/moyu-convert.py")
SERVICES = ("moyu-office.service", "moyu.service")


def run(*args: str | Path) -> None:
    subprocess.run([str(arg) for arg in args], check=True)


def check() -> None:
    sums_file = BASE / "SHA256SUMS"
    if not sums_file.exists():
        raise SystemExit("缺少 SHA256SUMS 校验文件")
    for line in sums_file.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        expected, name = line.split("  ", 1)
        target = BASE / name
        if not target.exists():
            raise SystemExit(f"缺少文件 {name}")
        actual = hashlib.sha256(target.read_bytes()).hexdigest()
        if actual != expected:
            raise SystemExit(f"校验失败 {name}")
    print("文件校验通过")


def setup(ip_str: str) -> None:
    ip = ipaddress.IPv4Address(ip_str)
    if not ip.is_private or ip.is_loopback or ip.is_link_local:
        raise SystemExit("请指定服务器局域网 IPv4 地址")
    lan = ipaddress.ip_network(f"{ip}/24", strict=False)
    if ip in (lan.network_address, lan.broadcast_address):
        raise SystemExit("无效的主机地址")
    if (
        platform.system() != "Linux"
        or platform.machine() != "x86_64"
        or sys.version_info[:2] != (3, 12)
    ):
        raise SystemExit("需要 Ubuntu x86_64 和 Python 3.12")
    if os.geteuid() != 0:
        raise SystemExit("请用 sudo 运行")

    for path in (APP_DIR, STATE_DIR, ENV_FILE, WORKER_PATH, *(UNITS_DIR / n for n in SERVICES)):
        if path.exists() or path.is_symlink():
            raise SystemExit(f"已有安装或数据，停止以避免覆盖 {path}")
    for exe in ("libreoffice", "systemctl", "useradd"):
        if not shutil.which(exe):
            raise SystemExit(f"缺少系统组件 {exe}")
    with socket.socket() as sock:
        sock.bind((str(ip), 8443))

    import grp
    import pwd

    if any(u.pw_name == "moyureader" for u in pwd.getpwall()) or any(
        g.gr_name == "moyureader" for g in grp.getgrall()
    ):
        raise SystemExit("moyureader 用户或组已存在")

    pw = getpass.getpass("设置站点 admin 密码（1 至 256 字符） ")
    if not 1 <= len(pw) <= 256 or pw != pw.strip() or pw != getpass.getpass("请再次输入 "):
        raise SystemExit("两次密码不一致或长度不在 1 至 256 字符")

    APP_DIR.mkdir(mode=0o755)
    run("/usr/bin/python3", "-m", "venv", APP_DIR / ".venv")
    python = APP_DIR / ".venv/bin/python"
    run(
        python,
        "-m",
        "pip",
        "install",
        "--no-index",
        "--find-links",
        BASE / "wheels",
        "--require-hashes",
        "-r",
        BASE / "requirements-offline.txt",
    )
    run(python, "-m", "pip", "check")

    shutil.copytree(
        BASE / "moyu",
        APP_DIR / "moyu",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )

    run(
        "/usr/sbin/useradd",
        "--system",
        "--user-group",
        "--no-create-home",
        "--home-dir",
        str(APP_DIR),
        "--shell",
        "/usr/sbin/nologin",
        "moyureader",
    )

    STATE_DIR.mkdir(mode=0o700)
    salt = os.urandom(16)
    verifier = hashlib.scrypt(
        pw.encode(), salt=salt, n=32768, r=8, p=1, dklen=64, maxmem=67108864
    )[:32]
    db = sqlite3.connect(STATE_DIR / "users.sqlite3")
    db.execute(
        "CREATE TABLE users("
        "name TEXT PRIMARY KEY, salt BLOB, verifier BLOB, "
        "admin INTEGER, editor INTEGER, active INTEGER)"
    )
    db.execute("INSERT INTO users VALUES('admin', ?, ?, 1, 1, 1)", (salt, verifier))
    db.commit()
    db.close()
    (STATE_DIR / "users.sqlite3").chmod(0o600)
    for path in (STATE_DIR, STATE_DIR / "users.sqlite3"):
        shutil.chown(path, "moyureader", "moyureader")

    ENV_DIR.mkdir(mode=0o755, exist_ok=True)
    ENV_FILE.write_text(
        "\n".join(
            [
                f"MOYU_HOST={ip}",
                "MOYU_PORT=8443",
                f"MOYU_LAN={lan}",
                f"MOYU_ALLOWED_HOSTS={ip}:8443",
                f"MOYU_STATE_DIR={STATE_DIR}",
                "MOYU_TLS_ENABLED=false",
                "MOYU_OFFICE_SOCKET=/run/moyu-office/convert",
                "",
            ]
        ),
        encoding="utf-8",
    )
    shutil.chown(ENV_FILE, group="moyureader")
    ENV_FILE.chmod(0o640)

    WORKER_PATH.parent.mkdir(exist_ok=True, parents=True)
    shutil.copyfile(APP_DIR / "moyu/convert.py", WORKER_PATH)
    WORKER_PATH.chmod(0o644)

    for unit in SERVICES:
        shutil.copyfile(DEPLOY_DIR / unit, UNITS_DIR / unit)
        (UNITS_DIR / unit).chmod(0o644)

    run("systemctl", "daemon-reload")
    run("systemctl", "enable", "--now", *SERVICES)
    time.sleep(2)
    for name in SERVICES:
        run("systemctl", "is-active", "--quiet", name)
    print(f"站点已启动 http://{ip}:8443  账号 admin")


if __name__ == "__main__":
    check()
    if sys.argv[1:] == ["--check"]:
        sys.exit(0)
    if len(sys.argv) != 2:
        raise SystemExit("用法 sudo python3 deploy/systemd/install.py 本机局域网IPv4")
    setup(sys.argv[1])
