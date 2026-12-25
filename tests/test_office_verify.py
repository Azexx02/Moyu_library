"""Integration tests for LibreOffice conversion (skipped if LibreOffice absent)."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

from moyu.convert import convert
from moyu.documents import modify_document, prepare_document, render_pdf_page


def _has_libreoffice() -> bool:
    return bool(shutil.which("libreoffice") or shutil.which("soffice"))


@unittest.skipUnless(_has_libreoffice(), "LibreOffice is not installed locally")
class TestOfficeVerification(unittest.TestCase):
    def test_docx_doc_pdf_conversion_pipeline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            txt = folder / "example.txt"
            txt.write_text("Hello world\nNew line", encoding="utf-8")
            executable = shutil.which("libreoffice") or shutil.which("soffice")
            assert executable is not None
            subprocess.run(
                [
                    executable,
                    f"-env:UserInstallation={(folder / 'user').as_uri()}",
                    "--headless",
                    "--convert-to",
                    "docx",
                    "--outdir",
                    str(folder),
                    str(txt),
                ],
                check=True,
                capture_output=True,
            )
            raw_docx = (folder / "example.docx").read_bytes()
            lock = threading.Lock()

            for ext in ("docx", "doc"):
                orig = convert(raw_docx, "docx", "doc") if ext == "doc" else raw_docx
                # Use direct convert monkeypatch for standalone verification without daemon
                from unittest import mock

                with mock.patch("moyu.documents.office", lambda d, s, dst, _sock=None: convert(d, s, dst)):
                    meta, preview = prepare_document(orig, ext, lock)
                    self.assertIsNotNone(preview)
                    meta["lines"][0] = "中文测试"
                    updated = modify_document(orig, ext, meta)
                    reloaded, _ = prepare_document(updated, ext, lock)
                    self.assertEqual(reloaded["lines"][0], "中文测试")

            self.assertTrue(render_pdf_page(preview, 0, lock).startswith(b"\x89PNG"))


if __name__ == "__main__":
    unittest.main()
