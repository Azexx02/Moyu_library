"""Unit tests for comic filename parsing and language detection."""

from __future__ import annotations

import unittest

from moyu.metadata import (
    detect_language_from_text,
    merge_parsed_meta,
    parse_comic_name,
    parse_comicinfo_xml,
    parse_info_json,
)


class TestMetadataParser(unittest.TestCase):
    def test_chinese_translation_folder_name(self) -> None:
        meta = parse_comic_name("123456 - (C103) [Circle (Artist)] 春日漫步 [中国翻訳] [DL版]")
        self.assertEqual(meta.author, "Circle (Artist)")
        self.assertEqual(meta.lang, "中文")
        self.assertEqual(meta.title, "春日漫步")

    def test_japanese_archive_name(self) -> None:
        meta = parse_comic_name("[作者名] テストの物語 [DL版].cbz")
        self.assertEqual(meta.author, "作者名")
        self.assertEqual(meta.lang, "日本語")
        self.assertEqual(meta.title, "テストの物語")

    def test_english_tag_and_zip_suffix(self) -> None:
        meta = parse_comic_name("[Author] My Great Comic [English] [Digital].zip")
        self.assertEqual(meta.author, "Author")
        self.assertEqual(meta.lang, "English")
        self.assertEqual(meta.title, "My Great Comic")

    def test_korean_script_heuristic(self) -> None:
        self.assertEqual(detect_language_from_text("안녕 세계"), "한국어")
        meta = parse_comic_name("한국 만화")
        self.assertEqual(meta.lang, "한국어")
        self.assertEqual(meta.title, "한국 만화")

    def test_fallback_when_all_tags_stripped(self) -> None:
        meta = parse_comic_name("[中文]")
        self.assertTrue(meta.title)

    def test_parse_comicinfo_xml_and_merge(self) -> None:
        xml = """<?xml version="1.0" encoding="utf-8"?>
        <ComicInfo>
          <Title>星海物语</Title>
          <Writer>山田</Writer>
          <Summary>一部短篇漫画。</Summary>
          <LanguageISO>zh-CN</LanguageISO>
          <Tags>科幻, 短篇，治愈</Tags>
        </ComicInfo>""".encode("utf-8")
        extra = parse_comicinfo_xml(xml)
        self.assertEqual(extra["title"], "星海物语")
        self.assertEqual(extra["author"], "山田")
        self.assertEqual(extra["lang"], "中文")
        self.assertEqual(extra["intro"], "一部短篇漫画。")
        self.assertEqual(extra["tags"], ["科幻", "短篇", "治愈"])

        merged = merge_parsed_meta(parse_comic_name("fallback.cbz"), extra)
        self.assertEqual(merged["title"], "星海物语")
        self.assertEqual(merged["lang"], "中文")

    def test_parse_info_json(self) -> None:
        raw = """{
          "title": "Sample Title",
          "artist": ["Alice"],
          "language": "japanese",
          "description": "Nice story",
          "tags": {"female": ["short"], "misc": ["color"]}
        }""".encode("utf-8")
        extra = parse_info_json(raw)
        self.assertEqual(extra["title"], "Sample Title")
        self.assertEqual(extra["author"], "Alice")
        self.assertEqual(extra["lang"], "日本語")
        self.assertEqual(extra["intro"], "Nice story")
        self.assertIn("short", extra["tags"])
        self.assertIn("color", extra["tags"])

    def test_multilingual_tags_and_no_short_iso_false_positives(self) -> None:
        self.assertEqual(
            parse_comic_name("[Author] Mi Comic [Español] [Digital].cbz").lang,
            "Español",
        )
        m_es = parse_comic_name("[Author] Historia [Español].cbz")
        self.assertEqual(m_es.lang, "Español")
        self.assertEqual(m_es.title, "Historia")
        self.assertEqual(parse_comic_name("[A] Titre [Français].zip").lang, "Français")
        self.assertEqual(parse_comic_name("[A] История [Русский].cbz").lang, "Русский")
        self.assertEqual(parse_comic_name("[A] Obra [Português].cbz").lang, "Português")
        self.assertEqual(parse_comic_name("[A] Artbook [Textless].cbz").lang, "无字")
        self.assertEqual(parse_comic_name("[A] Story [es].cbz").lang, "Español")

        # Script heuristics before Latin fallback
        self.assertEqual(detect_language_from_text("Привет мир"), "Русский")
        self.assertEqual(detect_language_from_text("สวัสดี"), "ไทย")
        self.assertEqual(detect_language_from_text("Año nuevo"), "Español")

        # Short ISO codes must not trigger inside normal English bracket phrases
        m_it = parse_comic_name("[Author] My Story (It happened).cbz")
        self.assertEqual(m_it.lang, "English")
        self.assertIn("(It happened)", m_it.title)
        m_id = parse_comic_name("[Author] My Story (Id 123).cbz")
        self.assertEqual(m_id.lang, "English")

    def test_parse_info_json_skips_translated_language_tag(self) -> None:
        raw = """{
          "title": "Historia",
          "tags": {"language": ["translated", "spanish"], "misc": ["color"]}
        }""".encode("utf-8")
        extra = parse_info_json(raw)
        self.assertEqual(extra["lang"], "Español")


if __name__ == "__main__":
    unittest.main()
