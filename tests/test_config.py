"""Unit tests for configuration parsing, SMB, Local, and WebDAV validation."""

from __future__ import annotations

import ipaddress
import tempfile
import unittest
from pathlib import Path

from moyu.config import Config, is_ip_allowed, normalize_ip
from moyu.library import natural_sort_key, validate_smb_path
from moyu.storage import detect_protocol, validate_local_path, validate_webdav_url


class TestConfig(unittest.TestCase):
    def test_defaults(self) -> None:
        cfg = Config.from_env({})
        self.assertEqual(cfg.host, "0.0.0.0")
        self.assertEqual(cfg.port, 8443)
        self.assertFalse(cfg.tls_enabled)
        self.assertTrue(cfg.trust_proxy)
        self.assertEqual(cfg.cookie_secure_mode, "auto")
        self.assertFalse(cfg.cookie_secure)
        self.assertEqual(cfg.allowed_client_nets, ())
        self.assertEqual(cfg.state_dir, Path("state"))
        self.assertEqual(cfg.cert_file, Path("state/certs/cert.pem"))
        self.assertEqual(cfg.key_file, Path("state/certs/key.pem"))
        self.assertEqual(cfg.office_socket, "/run/moyu-office/convert")
        self.assertEqual(cfg.allowed_hosts, ())
        self.assertEqual(cfg.local_roots, ())
        self.assertEqual(cfg.default_user_local_roots, "none")
        self.assertFalse(cfg.allow_public_webdav)
        self.assertTrue(cfg.webdav_verify_tls)
        self.assertEqual(cfg.translate_model, "gpt-4o-mini")

    def test_lan_fallback_and_overrides(self) -> None:
        cfg = Config.from_env({"MOYU_LAN": "192.168.10.0/24", "MOYU_PORT": "9443"})
        self.assertEqual(cfg.port, 9443)
        self.assertEqual(cfg.allowed_client_nets, (ipaddress.ip_network("192.168.10.0/24"),))
        self.assertEqual(cfg.allowed_nas_nets, (ipaddress.ip_network("192.168.10.0/24"),))

        cfg2 = Config.from_env(
            {
                "MOYU_LAN": "192.168.10.0/24",
                "MOYU_ALLOWED_CLIENT_NETS": "10.0.0.0/8",
                "MOYU_ALLOWED_NAS_NETS": "172.16.0.0/16",
                "MOYU_LOCAL_ROOTS": "/library,/extra",
                "MOYU_ALLOW_PUBLIC_WEBDAV": "true",
                "MOYU_WEBDAV_VERIFY_TLS": "false",
                "MOYU_TLS_ENABLED": "false",
                "MOYU_TRUST_PROXY": "false",
                "MOYU_ALLOWED_HOSTS": "moyu.lan:8443, 192.168.10.5",
                "MOYU_CERT_SANS": "192.168.10.5,moyu.lan",
                "MOYU_TRANSLATE_API_BASE": "https://api.example.com/v1",
                "MOYU_TRANSLATE_MODEL": "gemini-2.0-flash",
                "MOYU_TRANSLATE_TARGET_LANG": "English",
            }
        )
        self.assertEqual(cfg2.allowed_client_nets, (ipaddress.ip_network("10.0.0.0/8"),))
        self.assertEqual(cfg2.allowed_nas_nets, (ipaddress.ip_network("172.16.0.0/16"),))
        self.assertEqual(cfg2.local_roots, (Path("/library"), Path("/extra")))
        self.assertTrue(cfg2.allow_public_webdav)
        self.assertFalse(cfg2.webdav_verify_tls)
        self.assertFalse(cfg2.tls_enabled)
        self.assertFalse(cfg2.cookie_secure)
        self.assertEqual(cfg2.allowed_hosts, ("moyu.lan:8443", "192.168.10.5"))
        self.assertEqual(cfg2.cert_sans, ("192.168.10.5", "moyu.lan"))
        self.assertEqual(cfg2.translate_api_base, "https://api.example.com/v1")
        self.assertEqual(cfg2.translate_model, "gemini-2.0-flash")
        self.assertEqual(cfg2.translate_target_lang, "English")

    def test_cookie_secure_with_proxy(self) -> None:
        cfg = Config.from_env({"MOYU_TLS_ENABLED": "false", "MOYU_TRUST_PROXY": "true"})
        self.assertFalse(cfg.tls_enabled)
        self.assertTrue(cfg.trust_proxy)
        self.assertEqual(cfg.cookie_secure_mode, "auto")
        self.assertFalse(cfg.cookie_secure)

        cfg_explicit = Config.from_env(
            {"MOYU_TLS_ENABLED": "false", "MOYU_COOKIE_SECURE": "true"}
        )
        self.assertEqual(cfg_explicit.cookie_secure_mode, "true")
        self.assertTrue(cfg_explicit.cookie_secure)

    def test_labeled_local_roots(self) -> None:
        cfg = Config.from_env(
            {"MOYU_LOCAL_ROOTS": "漫画库=/library/comics, /library/docs, 电子书=/books"}
        )
        self.assertEqual(
            cfg.local_roots,
            (Path("/library/comics"), Path("/library/docs"), Path("/books")),
        )
        self.assertEqual(
            cfg.local_root_labels,
            (
                ("漫画库", Path("/library/comics")),
                ("/library/docs", Path("/library/docs")),
                ("电子书", Path("/books")),
            ),
        )

    def test_tls_opt_in(self) -> None:
        cfg = Config.from_env({"MOYU_TLS_ENABLED": "true"})
        self.assertTrue(cfg.tls_enabled)
        self.assertTrue(cfg.cookie_secure)

    def test_normalize_ipv4_mapped_ipv6(self) -> None:
        mapped = normalize_ip("::ffff:192.168.1.42")
        self.assertIsInstance(mapped, ipaddress.IPv4Address)
        self.assertEqual(str(mapped), "192.168.1.42")
        nets = (ipaddress.ip_network("192.168.1.0/24"),)
        self.assertTrue(is_ip_allowed(mapped, nets))

    def test_invalid_port_raises(self) -> None:
        with self.assertRaises(ValueError):
            Config.from_env({"MOYU_PORT": "70000"})

    def test_natural_sort_key(self) -> None:
        names = ["10.webp", "2.webp", "1.webp", "cover.jpg"]
        self.assertEqual(
            sorted(names, key=natural_sort_key), ["1.webp", "2.webp", "10.webp", "cover.jpg"]
        )

    def test_detect_protocol(self) -> None:
        self.assertEqual(detect_protocol(r"\\192.168.1.10\share"), "smb")
        self.assertEqual(detect_protocol("smb://192.168.1.10/share"), "smb")
        self.assertEqual(detect_protocol("/library/comics"), "local")
        self.assertEqual(detect_protocol("local:///library"), "local")
        self.assertEqual(detect_protocol("https://192.168.1.10:5006/dav"), "webdav")
        self.assertEqual(detect_protocol("davs://nas.local/comics"), "webdav")


class TestPathValidation(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = Config.from_env(
            {"MOYU_HOST": "192.168.1.170", "MOYU_LAN": "192.168.1.0/24"}
        )

    def test_valid_smb_paths(self) -> None:
        self.assertEqual(
            validate_smb_path(r"\\192.168.1.100\comics\book1", self.cfg),
            r"\\192.168.1.100\comics\book1",
        )
        self.assertEqual(
            validate_smb_path("smb://192.168.1.100/docs/notes/", self.cfg),
            r"\\192.168.1.100\docs\notes",
        )

    def test_rejects_invalid_smb_paths(self) -> None:
        bad_paths = [
            r"\\192.168.1.100",
            r"\\192.168.1.100\..\secret",
            r"\\192.168.1.100\share\bad*name",
            r"\\192.168.1.100\share\bad:name",
            r"\\192.168.1.170\share",
            r"\\192.168.1.0\share",
            r"\\192.168.1.255\share",
            r"\\127.0.0.1\share",
            r"\\8.8.8.8\share",
            r"\\169.254.1.10\share",
            r"\\192.168.2.10\share",
        ]
        for path in bad_paths:
            with self.subTest(path=path):
                with self.assertRaises(ValueError):
                    validate_smb_path(path, self.cfg)

    def test_local_path_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "library"
            sub = root / "comics"
            sub.mkdir(parents=True)
            outside = Path(tmp) / "secret"
            outside.mkdir()

            cfg = Config(local_roots=(root,))
            self.assertEqual(validate_local_path(str(sub), cfg), sub.resolve())
            self.assertEqual(validate_local_path("comics", cfg), sub.resolve())
            self.assertEqual(validate_local_path(f"local://{sub}", cfg), sub.resolve())

            with self.assertRaises(ValueError):
                validate_local_path(str(outside), cfg)
            with self.assertRaises(ValueError):
                validate_local_path(str(root / ".." / "secret"), cfg)

            empty_cfg = Config(local_roots=())
            with self.assertRaises(ValueError):
                validate_local_path(str(sub), empty_cfg)

    def test_webdav_url_validation(self) -> None:
        self.assertEqual(
            validate_webdav_url("davs://192.168.1.100:5006/comics", self.cfg),
            "https://192.168.1.100:5006/comics/",
        )
        with self.assertRaises(ValueError):
            validate_webdav_url("ftp://192.168.1.100/comics", self.cfg)
        with self.assertRaises(ValueError):
            validate_webdav_url("https://8.8.8.8/comics", self.cfg)
        with self.assertRaises(ValueError):
            validate_webdav_url("https://127.0.0.1/comics", self.cfg)
        with self.assertRaises(ValueError):
            validate_webdav_url("https://192.168.1.100/../secret", self.cfg)

        pub_cfg = Config(allow_public_webdav=True)
        self.assertEqual(
            validate_webdav_url("https://example.com/dav/books", pub_cfg),
            "https://example.com/dav/books/",
        )


if __name__ == "__main__":
    unittest.main()
