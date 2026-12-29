package com.moyu.reader

import com.moyu.reader.data.ArchiveParsing
import com.moyu.reader.data.LocalRepository
import com.moyu.reader.data.MetadataParser
import com.moyu.reader.data.NaturalSort
import com.moyu.reader.data.OfflineCacheParsing
import com.moyu.reader.model.AppSettings
import com.moyu.reader.model.ItemType
import com.moyu.reader.model.LocalBook
import com.moyu.reader.model.ReadDirection
import com.moyu.reader.model.ThemeMode
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File
import java.nio.file.Files
import java.util.zip.ZipEntry
import java.util.zip.ZipOutputStream

class ReaderCoreTest {
    @Test
    fun naturalSortOrdersNumbersCorrectly() {
        val list = listOf("page10.jpg", "page2.jpg", "page100.jpg", "page1.jpg", "page02.jpg")
        val sorted = list.sortedWith(NaturalSort)
        assertEquals(listOf("page1.jpg", "page2.jpg", "page02.jpg", "page10.jpg", "page100.jpg"), sorted)
    }

    @Test
    fun metadataParserHandlesNameAndJson() {
        val nameMeta = MetadataParser.parseComicName("(C100) [Alice] My Sample Comic.cbz")
        assertEquals("Alice", nameMeta.author)
        assertEquals("My Sample Comic", nameMeta.title)

        val json = """
            {"title":"Override Title","artist":"Bob","description":"Hello","language":"zh","tags":["日常","短篇"]}
        """.trimIndent().toByteArray(Charsets.UTF_8)
        val jsonMeta = MetadataParser.parseInfoJson(json)
        val merged = MetadataParser.mergeMeta(nameMeta, jsonMeta)
        assertEquals("Override Title", merged.title)
        assertEquals("Bob", merged.author)
        assertEquals("Hello", merged.summary)
        assertEquals("zh", merged.language)
        assertEquals(listOf("日常", "短篇"), merged.tags)
    }

    @Test
    fun zipComicListingAndCoverSeparation() {
        val tmp = Files.createTempFile("moyu_test_", ".cbz").toFile()
        try {
            ZipOutputStream(tmp.outputStream()).use { zos ->
                for (name in listOf("cover.jpg", "10.png", "2.png", "1.png", "__MACOSX/._1.png", "notes.txt")) {
                    zos.putNextEntry(ZipEntry(name))
                    zos.write(byteArrayOf(1, 2, 3))
                    zos.closeEntry()
                }
            }
            val (pages, cover) = ArchiveParsing.listZipComicPages(tmp)
            assertEquals("cover.jpg", cover)
            assertEquals(listOf("1.png", "2.png", "10.png"), pages)
        } finally {
            tmp.delete()
        }
    }

    @Test
    fun epubChapterParsingExtractsOrderedText() {
        val tmp = Files.createTempFile("moyu_test_", ".epub").toFile()
        try {
            ZipOutputStream(tmp.outputStream()).use { zos ->
                fun put(name: String, content: String) {
                    zos.putNextEntry(ZipEntry(name))
                    zos.write(content.toByteArray(Charsets.UTF_8))
                    zos.closeEntry()
                }
                put(
                    "META-INF/container.xml",
                    """<?xml version="1.0"?><container><rootfiles><rootfile full-path="OEBPS/content.opf"/></rootfiles></container>"""
                )
                put(
                    "OEBPS/content.opf",
                    """
                    <package>
                      <metadata><dc:title>Sample Book</dc:title></metadata>
                      <manifest>
                        <item id="c1" href="ch1.xhtml"/>
                        <item id="c2" href="ch2.xhtml"/>
                      </manifest>
                      <spine>
                        <itemref idref="c1"/>
                        <itemref idref="c2"/>
                      </spine>
                    </package>
                    """.trimIndent()
                )
                put("OEBPS/ch1.xhtml", "<html><head><title>第一章</title></head><body><p>Hello &amp; World</p></body></html>")
                put("OEBPS/ch2.xhtml", "<html><head><title>第二章</title></head><body><p>Second chapter text.</p></body></html>")
            }
            val (title, chapters) = ArchiveParsing.parseEpubChapters(tmp)
            assertEquals(2, chapters.size)
            assertEquals("第一章", chapters[0].title)
            assertTrue(chapters[0].text.contains("Hello & World"))
            assertEquals("第二章", chapters[1].title)
            assertTrue(title.isEmpty() || title == "Sample Book")
        } finally {
            tmp.delete()
        }
    }

    @Test
    fun repositoryPersistsStateRoundTrip() {
        val tmpDir = Files.createTempDirectory("moyu_repo_").toFile()
        try {
            val file = File(tmpDir, "state.json")
            val repo = LocalRepository(file)
            repo.addFolder("content://tree/1", "Comics")
            val book = LocalBook("b1", "Test", "Test.cbz", "content://b1", "content://tree/1", ItemType.COMIC_CBZ, 20)
            repo.updateCachedBooks(listOf(book))
            repo.saveProgress("b1", 7, 20)
            assertTrue(repo.toggleFavorite("b1"))
            repo.toggleBookmark("b1", 7, "Great page")
            val srv = repo.addOrUpdateServer("NAS", "192.168.1.50:8443/")
            repo.updateSettings(AppSettings(ThemeMode.DARK, ReadDirection.WEBTOON, volumeKeyTurn = false))

            val reloaded = LocalRepository(file)
            assertEquals(1, reloaded.state.folders.size)
            assertEquals(1, reloaded.state.cachedBooks.size)
            assertEquals(7, reloaded.state.progress["b1"]?.page)
            assertTrue(reloaded.state.favorites.contains("b1"))
            assertEquals(1, reloaded.state.bookmarks["b1"]?.size)
            assertEquals("http://192.168.1.50:8443", srv.url)
            assertEquals(ThemeMode.DARK, reloaded.state.settings.themeMode)
            assertFalse(reloaded.state.settings.volumeKeyTurn)

            // Offline cached books persistence
            val offBook = LocalBook(
                id = "off_123",
                title = "Remote Comic",
                displayName = "Remote Comic.cbz",
                uri = "file:///tmp/off_123.cbz",
                treeUri = "offline://HomeNAS",
                type = ItemType.COMIC_CBZ,
                pageCount = 12,
                sourceLabel = "HomeNAS",
                fileSizeBytes = 2048L
            )
            reloaded.upsertOfflineBook(offBook)
            val reloaded2 = LocalRepository(file)
            assertEquals(1, reloaded2.state.offlineBooks.size)
            assertTrue(reloaded2.state.offlineBooks[0].isOfflineCache)
            assertEquals("HomeNAS", reloaded2.state.offlineBooks[0].sourceLabel)
            reloaded2.removeOfflineBook("off_123")
            assertEquals(0, LocalRepository(file).state.offlineBooks.size)
        } finally {
            tmpDir.deleteRecursively()
        }
    }

    @Test
    fun offlineCacheParsingHandlesHeadersAndCatalog() {
        val utf8Name = OfflineCacheParsing.parseContentDispositionFilename(
            "attachment; filename*=UTF-8''%E6%BC%AB%E7%94%BB%20%5B%E4%B8%AD%E6%96%87%5D.cbz",
            "http://nas:8443/variants/abc/export?lang=zh"
        )
        assertEquals("漫画 [中文].cbz", utf8Name)

        val plainSanitized = OfflineCacheParsing.parseContentDispositionFilename(
            "attachment; filename=\"../../evil:name?.cbz\"",
            "http://nas:8443/download/book/abc"
        )
        assertEquals("evil_name_.cbz", plainSanitized)

        val sampleJson = """
            {
              "items": [
                ["k1", "Comic One", 24],
                ["k2", "Novel.epub", 0, "epub", "Novel.epub"]
              ],
              "variants": {
                "k1": [
                  {"lang": "简体中文", "render_mode": "lama", "done_pages": 24},
                  {"lang": "English", "render_mode": "bubble", "done_pages": 24}
                ]
              }
            }
        """.trimIndent()
        val parsed = OfflineCacheParsing.parseRemoteBooksJson(sampleJson)
        assertEquals(2, parsed.size)
        assertEquals("k1", parsed[0].key)
        assertEquals(listOf("简体中文"), parsed[0].bakedLangs)
        assertEquals("epub", parsed[1].docKind)
    }
}
