"""Unit tests for document decoding, DOCX XML editing, and PDF rendering."""

from __future__ import annotations

import io
import threading
import unittest
import zipfile

import pymupdf

from moyu.documents import (
    decode_text,
    get_pdf_annotations,
    modify_document,
    parse_epub,
    prepare_document,
    process_word_xml,
    read_epub_asset,
    render_pdf_page,
    search_pdf,
)


def _make_minimal_docx(paragraphs: list[str], signed: bool = False) -> bytes:
    body_xml = "".join(
        f'<w:p><w:r><w:t>{text}</w:t></w:r></w:p>' for text in paragraphs
    )
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{body_xml}</w:body></w:document>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", doc_xml.encode("utf-8"))
        if signed:
            zf.writestr("_xmlsignatures/sig1.xml", b"<sig/>")
    return buf.getvalue()


class TestTextDocuments(unittest.TestCase):
    def test_encodings_round_trip(self) -> None:
        for encoding in ("utf-8", "utf-8-sig", "utf-16", "gb18030"):
            with self.subTest(encoding=encoding):
                raw = "中国\r\n第二行".encode(encoding)
                text, detected = decode_text(raw)
                self.assertEqual(detected, encoding)
                self.assertIn("中国", text)
                updated = modify_document(raw, "txt", {"text": "测试\n新行"})
                self.assertEqual(updated, "测试\r\n新行".encode(encoding))

    def test_txt_size_limit(self) -> None:
        with self.assertRaises(ValueError):
            decode_text(b"a" * 100, max_bytes=50)


class TestWordDocuments(unittest.TestCase):
    def test_extract_and_edit_paragraphs(self) -> None:
        raw = _make_minimal_docx(["Hello world", "Second line"])
        lines = process_word_xml(raw)
        self.assertEqual(lines, ["Hello world", "Second line"])

        updated = process_word_xml(raw, ["中文测试", "Second line"])
        assert isinstance(updated, bytes)
        self.assertEqual(process_word_xml(updated), ["中文测试", "Second line"])

    def test_rejects_paragraph_count_mismatch(self) -> None:
        raw = _make_minimal_docx(["Only one"])
        with self.assertRaises(ValueError):
            process_word_xml(raw, ["One", "Two"])

    def test_rejects_newline_injection(self) -> None:
        raw = _make_minimal_docx(["Paragraph"])
        with self.assertRaises(ValueError):
            process_word_xml(raw, ["Line1\nLine2"])

    def test_rejects_signed_docx(self) -> None:
        raw = _make_minimal_docx(["Signed"], signed=True)
        with self.assertRaises(ValueError):
            process_word_xml(raw, ["Tampered"])


class TestPdfDocuments(unittest.TestCase):
    def test_render_annotations_and_read_only(self) -> None:
        doc = pymupdf.open()
        page = doc.new_page()
        page.add_text_annot((72, 72), "批注内容")
        raw = doc.tobytes()
        doc.close()

        lock = threading.Lock()
        meta, preview = prepare_document(raw, "pdf", lock)
        self.assertEqual(meta["pages"], 1)
        self.assertIsNotNone(preview)

        png = render_pdf_page(preview, 0, lock)
        self.assertTrue(png.startswith(b"\x89PNG"))
        self.assertEqual(get_pdf_annotations(preview, 0, lock), ["批注内容"])

        with self.assertRaises(IndexError):
            render_pdf_page(preview, 5, lock)

        with self.assertRaises(ValueError):
            modify_document(raw, "pdf", {})

    def test_pdf_toc_and_search(self) -> None:
        doc = pymupdf.open()
        p1 = doc.new_page()
        p1.insert_text((72, 72), "Hello MoyuWeb Reader")
        doc.new_page()
        doc.set_toc([[1, "Chapter One", 1]])
        raw = doc.tobytes()
        doc.close()

        lock = threading.Lock()
        meta, _ = prepare_document(raw, "pdf", lock)
        self.assertEqual(meta["toc"], [{"level": 1, "title": "Chapter One", "page": 1}])
        hits = search_pdf(raw, "MoyuWeb", lock)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["page"], 1)


def _make_minimal_epub() -> bytes:
    from PIL import Image

    img_buf = io.BytesIO()
    Image.new("RGB", (32, 32), "red").save(img_buf, "PNG")
    container = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>'
        "</container>"
    )
    opf = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" version="2.0">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        "<dc:title>测试电子书</dc:title><dc:creator>作者甲</dc:creator>"
        "</metadata>"
        "<manifest>"
        '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
        '<item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/>'
        '<item id="c2" href="ch2.xhtml" media-type="application/xhtml+xml"/>'
        '<item id="img1" href="images/pic.png" media-type="image/png"/>'
        "</manifest>"
        '<spine><itemref idref="c1"/><itemref idref="c2"/></spine>'
        "</package>"
    )
    ncx = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">'
        "<navMap>"
        '<navPoint id="n1"><navLabel><text>序章</text></navLabel><content src="ch1.xhtml"/></navPoint>'
        "</navMap></ncx>"
    )
    ch1 = '<html><body><h1>序章标题</h1><p>第一段内容。</p><img src="images/pic.png"/><p>第二段内容。</p></body></html>'
    ch2 = "<html><body><h2>第二章</h2><p>章节正文。</p></body></html>"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("META-INF/container.xml", container.encode("utf-8"))
        zf.writestr("OEBPS/content.opf", opf.encode("utf-8"))
        zf.writestr("OEBPS/toc.ncx", ncx.encode("utf-8"))
        zf.writestr("OEBPS/ch1.xhtml", ch1.encode("utf-8"))
        zf.writestr("OEBPS/ch2.xhtml", ch2.encode("utf-8"))
        zf.writestr("OEBPS/images/pic.png", img_buf.getvalue())
    return buf.getvalue()


class TestEpubDocuments(unittest.TestCase):
    def test_parse_epub_chapters_and_images(self) -> None:
        raw = _make_minimal_epub()
        meta = parse_epub(raw)
        self.assertEqual(meta["kind"], "epub")
        self.assertEqual(meta["title"], "测试电子书")
        self.assertEqual(meta["author"], "作者甲")
        self.assertEqual(len(meta["chapters"]), 2)
        self.assertEqual(meta["chapters"][0]["title"], "序章")
        self.assertIn("第一段内容。", meta["chapters"][0]["text"])
        self.assertTrue(any(b["t"] == "img" and b["src"] == "OEBPS/images/pic.png" for b in meta["chapters"][0]["blocks"]))
        self.assertEqual(meta["chapters"][1]["title"], "第二章")

        img_data, ctype = read_epub_asset(raw, "OEBPS/images/pic.png")
        self.assertEqual(ctype, "image/png")
        self.assertTrue(img_data.startswith(b"\x89PNG"))

        with self.assertRaises(ValueError):
            read_epub_asset(raw, "../secret.png")

        with self.assertRaises(ValueError):
            modify_document(raw, "epub", {})

    def test_markdown_round_trip(self) -> None:
        raw = "# 标题\r\n正文".encode("utf-8")
        updated = modify_document(raw, "md", {"text": "# 新标题\n内容"})
        self.assertEqual(updated, "# 新标题\r\n内容".encode("utf-8"))


if __name__ == "__main__":
    unittest.main()
