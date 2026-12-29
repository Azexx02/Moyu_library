package com.moyu.reader.data

import android.content.Context
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.pdf.PdfRenderer
import android.net.Uri
import android.os.ParcelFileDescriptor
import android.provider.DocumentsContract
import android.provider.OpenableColumns
import com.moyu.reader.model.ComicPageRef
import com.moyu.reader.model.EpubChapter
import com.moyu.reader.model.ItemType
import com.moyu.reader.model.LocalBook
import com.moyu.reader.model.LocalFolder
import com.moyu.reader.model.ParsedMeta
import org.w3c.dom.Element
import java.io.ByteArrayInputStream
import javax.xml.parsers.DocumentBuilderFactory
import java.io.File
import java.io.FileInputStream
import java.io.FileOutputStream
import java.nio.ByteBuffer
import java.nio.charset.CharacterCodingException
import java.nio.charset.Charset
import java.nio.charset.CodingErrorAction
import java.util.zip.ZipFile

object ArchiveParsing {
    val imageExts = setOf(".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif")
    val zipExts = setOf(".cbz", ".zip")
    val pdfExts = setOf(".pdf")
    val epubExts = setOf(".epub")
    val textExts = setOf(".txt", ".md")

    fun extOf(name: String): String {
        val idx = name.lastIndexOf('.')
        return if (idx >= 0) name.substring(idx).lowercase() else ""
    }

    fun isValidZipImage(entryName: String): Boolean {
        if (entryName.endsWith("/") || entryName.contains('\\') || entryName.contains('\u0000')) {
            return false
        }
        val parts = entryName.split('/')
        if (parts.any { it.isEmpty() || it == "." || it == ".." || it.startsWith(".") || it == "__MACOSX" }) {
            return false
        }
        return extOf(parts.last()) in imageExts
    }

    fun listZipComicPages(zipFile: File): Pair<List<String>, String?> {
        ZipFile(zipFile).use { zf ->
            val all = mutableListOf<String>()
            val entries = zf.entries()
            while (entries.hasMoreElements()) {
                val e = entries.nextElement()
                if (!e.isDirectory && isValidZipImage(e.name)) all.add(e.name)
            }
            if (all.isEmpty()) return emptyList<String>() to null
            var cover: String? = null
            val pages = mutableListOf<String>()
            for (name in all) {
                val base = name.substringAfterLast('/').lowercase()
                if (base.startsWith("cover.") || base.startsWith("thumb.")) {
                    if (cover == null) cover = name
                } else {
                    pages.add(name)
                }
            }
            val finalPages = if (pages.isNotEmpty()) pages else all
            finalPages.sortWith(NaturalSort)
            return finalPages to (cover ?: finalPages.first())
        }
    }

    fun readZipMetadata(zipFile: File): ParsedMeta? {
        ZipFile(zipFile).use { zf ->
            val entries = zf.entries()
            var xmlEntry: String? = null
            var jsonEntry: String? = null
            while (entries.hasMoreElements()) {
                val e = entries.nextElement()
                if (e.isDirectory) continue
                val base = e.name.substringAfterLast('/').lowercase()
                if (base == "comicinfo.xml" && xmlEntry == null) xmlEntry = e.name
                if (base == "info.json" && jsonEntry == null) jsonEntry = e.name
            }
            if (xmlEntry != null) {
                zf.getEntry(xmlEntry)?.let { entry ->
                    zf.getInputStream(entry).use { return MetadataParser.parseComicInfoXml(it.readBytes()) }
                }
            }
            if (jsonEntry != null) {
                zf.getEntry(jsonEntry)?.let { entry ->
                    zf.getInputStream(entry).use { return MetadataParser.parseInfoJson(it.readBytes()) }
                }
            }
        }
        return null
    }

    fun parseEpubChapters(epubFile: File): Pair<String, List<EpubChapter>> {
        ZipFile(epubFile).use { zf ->
            val containerEntry = zf.getEntry("META-INF/container.xml") ?: return "" to emptyList()
            val containerXml = zf.getInputStream(containerEntry).use { it.readBytes() }
            val opfPath = findOpfPath(containerXml) ?: return "" to emptyList()
            val opfEntry = zf.getEntry(opfPath) ?: return "" to emptyList()
            val opfBytes = zf.getInputStream(opfEntry).use { it.readBytes() }
            val opfDir = opfPath.substringBeforeLast('/', "")
            val (bookTitle, manifest, spine) = parseOpf(opfBytes)

            val chapters = mutableListOf<EpubChapter>()
            spine.forEachIndexed { idx, idref ->
                val href = manifest[idref] ?: return@forEachIndexed
                val cleanHref = href.substringBefore('#')
                val fullPath = if (opfDir.isEmpty()) cleanHref else "$opfDir/$cleanHref"
                val normPath = normalizeZipPath(fullPath)
                val entry = zf.getEntry(normPath) ?: return@forEachIndexed
                val html = zf.getInputStream(entry).use { decodeSmartText(it.readBytes()) }
                val title = extractHtmlTitle(html).ifEmpty { "第 ${idx + 1} 章" }
                val text = htmlToPlainText(html)
                if (text.isNotBlank()) {
                    chapters.add(EpubChapter(title = title, text = text))
                }
            }
            return bookTitle to chapters
        }
    }

    private fun normalizeZipPath(path: String): String {
        val out = mutableListOf<String>()
        for (part in path.split('/')) {
            when (part) {
                "", "." -> {}
                ".." -> if (out.isNotEmpty()) out.removeAt(out.lastIndex)
                else -> out.add(part)
            }
        }
        return out.joinToString("/")
    }

    private fun findOpfPath(containerXml: ByteArray): String? {
        return try {
            val dbf = DocumentBuilderFactory.newInstance().apply {
                isNamespaceAware = false
                try { setFeature("http://apache.org/xml/features/disallow-doctype-decl", true) } catch (_: Exception) {}
                try { setFeature("http://xml.org/sax/features/external-general-entities", false) } catch (_: Exception) {}
                try { setFeature("http://xml.org/sax/features/external-parameter-entities", false) } catch (_: Exception) {}
            }
            val doc = dbf.newDocumentBuilder().parse(ByteArrayInputStream(containerXml))
            val nodes = doc.getElementsByTagName("*")
            for (i in 0 until nodes.length) {
                val el = nodes.item(i) as? Element ?: continue
                if (el.tagName.substringAfterLast(':').equals("rootfile", ignoreCase = true)) {
                    val path = el.getAttribute("full-path")
                    if (!path.isNullOrBlank()) return path
                }
            }
            null
        } catch (_: Exception) {
            null
        }
    }

    private data class OpfData(
        val title: String,
        val manifest: Map<String, String>,
        val spine: List<String>
    )

    private fun parseOpf(opfBytes: ByteArray): OpfData {
        var title = ""
        val manifest = LinkedHashMap<String, String>()
        val spine = mutableListOf<String>()
        try {
            val dbf = DocumentBuilderFactory.newInstance().apply {
                isNamespaceAware = false
                try { setFeature("http://apache.org/xml/features/disallow-doctype-decl", true) } catch (_: Exception) {}
                try { setFeature("http://xml.org/sax/features/external-general-entities", false) } catch (_: Exception) {}
                try { setFeature("http://xml.org/sax/features/external-parameter-entities", false) } catch (_: Exception) {}
            }
            val doc = dbf.newDocumentBuilder().parse(ByteArrayInputStream(opfBytes))
            val nodes = doc.getElementsByTagName("*")
            for (i in 0 until nodes.length) {
                val el = nodes.item(i) as? Element ?: continue
                when (el.tagName.substringAfterLast(':').lowercase()) {
                    "title" -> if (title.isEmpty()) title = el.textContent?.trim() ?: ""
                    "item" -> {
                        val id = el.getAttribute("id")
                        val href = el.getAttribute("href")
                        if (!id.isNullOrBlank() && !href.isNullOrBlank()) {
                            manifest[id] = href
                        }
                    }
                    "itemref" -> {
                        val idref = el.getAttribute("idref")
                        if (!idref.isNullOrBlank()) spine.add(idref)
                    }
                }
            }
        } catch (_: Exception) {
        }
        return OpfData(title, manifest, spine)
    }

    private val titleRegex = Regex("<title[^>]*>(.*?)</title>", setOf(RegexOption.IGNORE_CASE, RegexOption.DOT_MATCHES_ALL))
    private val scriptStyleRegex = Regex("<(script|style)[^>]*>.*?</\\1>", setOf(RegexOption.IGNORE_CASE, RegexOption.DOT_MATCHES_ALL))
    private val blockBreakRegex = Regex("</?(p|div|br|h[1-6]|li|blockquote|tr|section|article)[^>]*>", RegexOption.IGNORE_CASE)
    private val tagRegex = Regex("<[^>]+>")
    private val multiBlankRegex = Regex("\n{3,}")

    private fun extractHtmlTitle(html: String): String {
        val raw = titleRegex.find(html)?.groupValues?.get(1) ?: return ""
        return decodeHtmlEntities(tagRegex.replace(raw, "")).trim()
    }

    fun htmlToPlainText(html: String): String {
        var s = scriptStyleRegex.replace(html, "")
        s = blockBreakRegex.replace(s, "\n")
        s = tagRegex.replace(s, "")
        s = decodeHtmlEntities(s)
        s = s.replace("\r\n", "\n").replace('\r', '\n')
        val lines = s.lines().map { it.trim() }
        val joined = lines.joinToString("\n")
        return multiBlankRegex.replace(joined, "\n\n").trim()
    }

    private fun decodeHtmlEntities(text: String): String =
        text.replace("&nbsp;", " ")
            .replace("&lt;", "<")
            .replace("&gt;", ">")
            .replace("&amp;", "&")
            .replace("&quot;", "\"")
            .replace("&#39;", "'")
            .replace("&apos;", "'")

    fun decodeSmartText(bytes: ByteArray): String {
        if (bytes.isEmpty()) return ""
        // Strip UTF-8 BOM
        val clean = if (bytes.size >= 3 &&
            bytes[0] == 0xEF.toByte() && bytes[1] == 0xBB.toByte() && bytes[2] == 0xBF.toByte()
        ) {
            bytes.copyOfRange(3, bytes.size)
        } else {
            bytes
        }
        val utf8Decoder = Charsets.UTF_8.newDecoder()
            .onMalformedInput(CodingErrorAction.REPORT)
            .onUnmappableCharacter(CodingErrorAction.REPORT)
        try {
            return utf8Decoder.decode(ByteBuffer.wrap(clean)).toString()
        } catch (_: CharacterCodingException) {
        }
        for (name in listOf("GB18030", "GBK", "Shift_JIS", "ISO-8859-1")) {
            try {
                return Charset.forName(name).decode(ByteBuffer.wrap(clean)).toString()
            } catch (_: Exception) {
            }
        }
        return String(clean, Charsets.UTF_8)
    }
}

class ArchiveAndDocEngine(private val context: Context) {
    private val archiveCacheDir = File(context.cacheDir, "archives").apply { mkdirs() }
    private val thumbCacheDir = File(context.cacheDir, "thumbs").apply { mkdirs() }
    private val maxArchiveCacheBytes = 256L * 1024L * 1024L
    private val maxTextBytes = 10 * 1024 * 1024

    fun cacheSizeBytes(): Long = dirSize(archiveCacheDir) + dirSize(thumbCacheDir)

    fun clearCache() {
        archiveCacheDir.listFiles()?.forEach { it.delete() }
        thumbCacheDir.listFiles()?.forEach { it.delete() }
    }

    private fun dirSize(dir: File): Long =
        dir.listFiles()?.sumOf { if (it.isFile) it.length() else 0L } ?: 0L

    fun getOrCopyArchive(book: LocalBook, ext: String = "zip"): File {
        val uri = Uri.parse(book.uri)
        if (uri.scheme.equals("file", ignoreCase = true) && !uri.path.isNullOrEmpty()) {
            val direct = File(uri.path!!)
            if (direct.exists() && direct.isFile) return direct
        }
        val safeFile = File(archiveCacheDir, "${book.id}.$ext")
        if (safeFile.exists() && safeFile.length() > 0L) {
            safeFile.setLastModified(System.currentTimeMillis())
            return safeFile
        }
        evictArchiveCacheIfNeeded()
        val tmp = File(archiveCacheDir, "${book.id}.tmp")
        context.contentResolver.openInputStream(uri)?.use { input ->
            FileOutputStream(tmp).use { output ->
                input.copyTo(output, bufferSize = 64 * 1024)
            }
        } ?: throw IllegalStateException("无法读取本地文件")
        tmp.renameTo(safeFile)
        return safeFile
    }

    private fun evictArchiveCacheIfNeeded() {
        val files = archiveCacheDir.listFiles()?.filter { it.isFile }?.sortedBy { it.lastModified() }
            ?: return
        var total = files.sumOf { it.length() }
        for (f in files) {
            if (total <= maxArchiveCacheBytes) break
            val len = f.length()
            if (f.delete()) total -= len
        }
    }

    fun getCoverBitmap(book: LocalBook): Bitmap? {
        val thumbFile = File(thumbCacheDir, "${book.id}.jpg")
        if (thumbFile.exists() && thumbFile.length() > 0L) {
            return BitmapFactory.decodeFile(thumbFile.absolutePath)
        }
        val bmp = when (book.type) {
            ItemType.COMIC_CBZ -> {
                val zf = getOrCopyArchive(book, "zip")
                val (_, cover) = ArchiveParsing.listZipComicPages(zf)
                if (cover != null) decodeZipEntry(zf, cover, 480) else null
            }
            ItemType.COMIC_FOLDER -> {
                book.coverRef?.let { decodeUriBitmap(Uri.parse(it), 480) }
            }
            ItemType.PDF -> renderPdfPage(book, 0, 480)
            else -> null
        } ?: return null

        try {
            FileOutputStream(thumbFile).use { out ->
                bmp.compress(Bitmap.CompressFormat.JPEG, 82, out)
            }
        } catch (_: Exception) {
        }
        return bmp
    }

    fun listComicPages(book: LocalBook): List<ComicPageRef> {
        return when (book.type) {
            ItemType.COMIC_CBZ -> {
                val zf = getOrCopyArchive(book, "zip")
                val (pages, _) = ArchiveParsing.listZipComicPages(zf)
                pages.map { ComicPageRef(name = it.substringAfterLast('/'), uriOrEntry = it) }
            }
            ItemType.COMIC_FOLDER -> {
                val folderUri = Uri.parse(book.uri)
                val treeUri = book.treeUri?.let { Uri.parse(it) } ?: folderUri
                val children = queryChildren(treeUri, folderUri)
                    .filter { !it.isDir && ArchiveParsing.extOf(it.name) in ArchiveParsing.imageExts }
                    .sortedWith { a, b -> NaturalSort.compare(a.name, b.name) }
                val numeric = children.filter { it.name.substringBefore('.').all(Char::isDigit) && it.name.contains('.') }
                val chosen = if (numeric.isNotEmpty()) numeric else children
                chosen.map { ComicPageRef(name = it.name, uriOrEntry = it.uri.toString()) }
            }
            else -> emptyList()
        }
    }

    fun decodeComicPage(book: LocalBook, ref: ComicPageRef, maxDim: Int = 2048): Bitmap? {
        return when (book.type) {
            ItemType.COMIC_CBZ -> decodeZipEntry(getOrCopyArchive(book, "zip"), ref.uriOrEntry, maxDim)
            ItemType.COMIC_FOLDER -> decodeUriBitmap(Uri.parse(ref.uriOrEntry), maxDim)
            else -> null
        }
    }

    private fun decodeZipEntry(zipFile: File, entryName: String, maxDim: Int): Bitmap? {
        return try {
            ZipFile(zipFile).use { zf ->
                val entry = zf.getEntry(entryName) ?: return null
                val bytes = zf.getInputStream(entry).use { it.readBytes() }
                decodeBytesBitmap(bytes, maxDim)
            }
        } catch (_: Exception) {
            null
        }
    }

    private fun decodeUriBitmap(uri: Uri, maxDim: Int): Bitmap? {
        return try {
            val opts = BitmapFactory.Options().apply { inJustDecodeBounds = true }
            context.contentResolver.openInputStream(uri)?.use {
                BitmapFactory.decodeStream(it, null, opts)
            }
            opts.inSampleSize = calcSampleSize(opts.outWidth, opts.outHeight, maxDim)
            opts.inJustDecodeBounds = false
            opts.inPreferredConfig = Bitmap.Config.RGB_565
            context.contentResolver.openInputStream(uri)?.use {
                BitmapFactory.decodeStream(it, null, opts)
            }
        } catch (_: Exception) {
            null
        }
    }

    private fun decodeBytesBitmap(bytes: ByteArray, maxDim: Int): Bitmap? {
        val opts = BitmapFactory.Options().apply { inJustDecodeBounds = true }
        BitmapFactory.decodeByteArray(bytes, 0, bytes.size, opts)
        opts.inSampleSize = calcSampleSize(opts.outWidth, opts.outHeight, maxDim)
        opts.inJustDecodeBounds = false
        opts.inPreferredConfig = Bitmap.Config.RGB_565
        return BitmapFactory.decodeByteArray(bytes, 0, bytes.size, opts)
    }

    private fun calcSampleSize(w: Int, h: Int, maxDim: Int): Int {
        if (w <= 0 || h <= 0) return 1
        var sample = 1
        val largest = maxOf(w, h)
        while (largest / sample > maxDim) sample *= 2
        return sample
    }

    fun getPdfPageCount(book: LocalBook): Int {
        return try {
            openPdfRenderer(book) { it.pageCount }
        } catch (_: Exception) {
            0
        }
    }

    fun renderPdfPage(book: LocalBook, pageIndex: Int, targetWidth: Int = 1440): Bitmap? {
        return try {
            openPdfRenderer(book) { renderer ->
                if (pageIndex < 0 || pageIndex >= renderer.pageCount) return@openPdfRenderer null
                renderer.openPage(pageIndex).use { page ->
                    val scale = targetWidth.toFloat() / page.width.coerceAtLeast(1)
                    val bmpW = (page.width * scale).toInt().coerceIn(64, 2400)
                    val bmpH = (page.height * scale).toInt().coerceIn(64, 3600)
                    val bmp = Bitmap.createBitmap(bmpW, bmpH, Bitmap.Config.ARGB_8888)
                    val canvas = Canvas(bmp)
                    canvas.drawColor(Color.WHITE)
                    page.render(bmp, null, null, PdfRenderer.Page.RENDER_MODE_FOR_DISPLAY)
                    bmp
                }
            }
        } catch (_: Exception) {
            null
        }
    }

    private fun <T> openPdfRenderer(book: LocalBook, block: (PdfRenderer) -> T): T {
        val cached = getOrCopyArchive(book, "pdf")
        ParcelFileDescriptor.open(cached, ParcelFileDescriptor.MODE_READ_ONLY).use { pfd ->
            PdfRenderer(pfd).use { renderer ->
                return block(renderer)
            }
        }
    }

    fun loadEpub(book: LocalBook): Pair<String, List<EpubChapter>> {
        val file = getOrCopyArchive(book, "epub")
        return ArchiveParsing.parseEpubChapters(file)
    }

    fun loadText(book: LocalBook): String {
        val uri = Uri.parse(book.uri)
        val stream = if (uri.scheme.equals("file", ignoreCase = true) && !uri.path.isNullOrEmpty()) {
            FileInputStream(File(uri.path!!))
        } else {
            context.contentResolver.openInputStream(uri)
        } ?: return ""
        val bytes = stream.use { input ->
            val buf = ByteArray(minOf(maxTextBytes, 64 * 1024))
            val out = java.io.ByteArrayOutputStream()
            var total = 0
            while (total < maxTextBytes) {
                val n = input.read(buf)
                if (n <= 0) break
                val take = minOf(n, maxTextBytes - total)
                out.write(buf, 0, take)
                total += take
            }
            out.toByteArray()
        }
        return ArchiveParsing.decodeSmartText(bytes)
    }

    fun inspectLocalFile(
        file: File,
        serverName: String,
        displayTitle: String = "",
        stableId: String? = null
    ): LocalBook? {
        if (!file.exists() || !file.isFile) return null
        val name = displayTitle.ifEmpty { file.name }
        val ext = ArchiveParsing.extOf(file.name).ifEmpty { ArchiveParsing.extOf(name) }
        val id = stableId ?: "off_${sha256Short(file.absolutePath)}"
        val fileUri = file.toURI().toString()
        val treeRef = "offline://$serverName"
        val baseMeta = MetadataParser.parseComicName(name)
        return when {
            ext in ArchiveParsing.zipExts -> {
                val (pages, _) = ArchiveParsing.listZipComicPages(file)
                if (pages.isEmpty()) return null
                val merged = MetadataParser.mergeMeta(baseMeta, ArchiveParsing.readZipMetadata(file))
                LocalBook(
                    id = id,
                    title = merged.title.ifEmpty { baseMeta.title },
                    displayName = name,
                    uri = fileUri,
                    treeUri = treeRef,
                    type = ItemType.COMIC_CBZ,
                    pageCount = pages.size,
                    author = merged.author,
                    summary = merged.summary,
                    language = merged.language,
                    tags = merged.tags,
                    lastModified = file.lastModified(),
                    sourceLabel = serverName,
                    fileSizeBytes = file.length()
                )
            }
            ext in ArchiveParsing.pdfExts -> {
                val stub = LocalBook(
                    id = id,
                    title = baseMeta.title,
                    displayName = name,
                    uri = fileUri,
                    treeUri = treeRef,
                    type = ItemType.PDF,
                    pageCount = 0,
                    lastModified = file.lastModified(),
                    sourceLabel = serverName,
                    fileSizeBytes = file.length()
                )
                stub.copy(pageCount = getPdfPageCount(stub))
            }
            ext in ArchiveParsing.epubExts -> {
                val (title, chapters) = ArchiveParsing.parseEpubChapters(file)
                LocalBook(
                    id = id,
                    title = title.ifEmpty { baseMeta.title },
                    displayName = name,
                    uri = fileUri,
                    treeUri = treeRef,
                    type = ItemType.EPUB,
                    pageCount = chapters.size.coerceAtLeast(1),
                    lastModified = file.lastModified(),
                    sourceLabel = serverName,
                    fileSizeBytes = file.length()
                )
            }
            ext in ArchiveParsing.textExts -> {
                LocalBook(
                    id = id,
                    title = baseMeta.title,
                    displayName = name,
                    uri = fileUri,
                    treeUri = treeRef,
                    type = ItemType.TEXT,
                    pageCount = 1,
                    lastModified = file.lastModified(),
                    sourceLabel = serverName,
                    fileSizeBytes = file.length()
                )
            }
            else -> null
        }
    }

    fun getDisplayName(uri: Uri): String {
        return try {
            context.contentResolver.query(uri, arrayOf(OpenableColumns.DISPLAY_NAME), null, null, null)?.use { c ->
                if (c.moveToFirst()) c.getString(0) else null
            }
        } catch (_: Exception) {
            null
        } ?: uri.lastPathSegment?.substringAfterLast('/') ?: "未命名文件"
    }

    fun inspectSingleFileUri(uri: Uri): LocalBook? {
        val name = getDisplayName(uri)
        val ext = ArchiveParsing.extOf(name)
        val id = sha256Short(uri.toString())
        val baseMeta = MetadataParser.parseComicName(name)
        return when {
            ext in ArchiveParsing.zipExts -> {
                val tmpBook = LocalBook(id, baseMeta.title, name, uri.toString(), null, ItemType.COMIC_CBZ, 0)
                val zf = getOrCopyArchive(tmpBook, "zip")
                val (pages, _) = ArchiveParsing.listZipComicPages(zf)
                if (pages.isEmpty()) return null
                val merged = MetadataParser.mergeMeta(baseMeta, ArchiveParsing.readZipMetadata(zf))
                tmpBook.copy(
                    title = merged.title.ifEmpty { baseMeta.title },
                    author = merged.author,
                    summary = merged.summary,
                    language = merged.language,
                    tags = merged.tags,
                    pageCount = pages.size
                )
            }
            ext in ArchiveParsing.pdfExts -> {
                val tmpBook = LocalBook(id, baseMeta.title, name, uri.toString(), null, ItemType.PDF, 0)
                tmpBook.copy(pageCount = getPdfPageCount(tmpBook))
            }
            ext in ArchiveParsing.epubExts -> {
                val tmpBook = LocalBook(id, baseMeta.title, name, uri.toString(), null, ItemType.EPUB, 0)
                val (title, chapters) = loadEpub(tmpBook)
                tmpBook.copy(
                    title = title.ifEmpty { baseMeta.title },
                    pageCount = chapters.size.coerceAtLeast(1)
                )
            }
            ext in ArchiveParsing.textExts -> {
                LocalBook(id, baseMeta.title, name, uri.toString(), null, ItemType.TEXT, 1)
            }
            else -> null
        }
    }

    private data class ChildDoc(
        val uri: Uri,
        val name: String,
        val isDir: Boolean,
        val lastModified: Long
    )

    private fun queryChildren(treeUri: Uri, parentDocUri: Uri): List<ChildDoc> {
        val parentDocId = try {
            DocumentsContract.getDocumentId(parentDocUri)
        } catch (_: Exception) {
            DocumentsContract.getTreeDocumentId(treeUri)
        }
        val childrenUri = DocumentsContract.buildChildDocumentsUriUsingTree(treeUri, parentDocId)
        val projection = arrayOf(
            DocumentsContract.Document.COLUMN_DOCUMENT_ID,
            DocumentsContract.Document.COLUMN_DISPLAY_NAME,
            DocumentsContract.Document.COLUMN_MIME_TYPE,
            DocumentsContract.Document.COLUMN_LAST_MODIFIED
        )
        val result = mutableListOf<ChildDoc>()
        try {
            context.contentResolver.query(childrenUri, projection, null, null, null)?.use { c ->
                while (c.moveToNext()) {
                    val docId = c.getString(0) ?: continue
                    val name = c.getString(1) ?: continue
                    if (name.startsWith(".")) continue
                    val mime = c.getString(2) ?: ""
                    val modified = if (c.isNull(3)) 0L else c.getLong(3)
                    val isDir = mime == DocumentsContract.Document.MIME_TYPE_DIR
                    val childUri = DocumentsContract.buildDocumentUriUsingTree(treeUri, docId)
                    result.add(ChildDoc(childUri, name, isDir, modified))
                }
            }
        } catch (_: Exception) {
        }
        return result
    }

    fun scanFolderTree(folder: LocalFolder, maxDepth: Int = 8): List<LocalBook> {
        val treeUri = Uri.parse(folder.treeUri)
        val rootDocId = DocumentsContract.getTreeDocumentId(treeUri)
        val rootDocUri = DocumentsContract.buildDocumentUriUsingTree(treeUri, rootDocId)
        val out = mutableListOf<LocalBook>()

        fun walk(dirUri: Uri, dirName: String, depth: Int) {
            if (depth > maxDepth) return
            val children = queryChildren(treeUri, dirUri)
            val imgs = mutableListOf<ChildDoc>()
            var coverImg: ChildDoc? = null
            var metaFile: ChildDoc? = null

            for (ch in children) {
                if (ch.isDir) {
                    walk(ch.uri, ch.name, depth + 1)
                    continue
                }
                val lower = ch.name.lowercase()
                val ext = ArchiveParsing.extOf(lower)
                when {
                    ext in ArchiveParsing.zipExts -> {
                        val id = sha256Short(ch.uri.toString())
                        val base = MetadataParser.parseComicName(ch.name)
                        val stub = LocalBook(id, base.title, ch.name, ch.uri.toString(), folder.treeUri, ItemType.COMIC_CBZ, 0, lastModified = ch.lastModified)
                        try {
                            val zf = getOrCopyArchive(stub, "zip")
                            val (pages, _) = ArchiveParsing.listZipComicPages(zf)
                            if (pages.isNotEmpty()) {
                                val merged = MetadataParser.mergeMeta(base, ArchiveParsing.readZipMetadata(zf))
                                out.add(
                                    stub.copy(
                                        title = merged.title.ifEmpty { base.title },
                                        author = merged.author,
                                        summary = merged.summary,
                                        language = merged.language,
                                        tags = merged.tags,
                                        pageCount = pages.size
                                    )
                                )
                            }
                        } catch (_: Exception) {
                        }
                    }
                    ext in ArchiveParsing.pdfExts -> {
                        val id = sha256Short(ch.uri.toString())
                        val base = MetadataParser.parseComicName(ch.name)
                        out.add(
                            LocalBook(id, base.title, ch.name, ch.uri.toString(), folder.treeUri, ItemType.PDF, 0, lastModified = ch.lastModified)
                        )
                    }
                    ext in ArchiveParsing.epubExts -> {
                        val id = sha256Short(ch.uri.toString())
                        val base = MetadataParser.parseComicName(ch.name)
                        out.add(
                            LocalBook(id, base.title, ch.name, ch.uri.toString(), folder.treeUri, ItemType.EPUB, 0, lastModified = ch.lastModified)
                        )
                    }
                    ext in ArchiveParsing.textExts -> {
                        val id = sha256Short(ch.uri.toString())
                        val base = MetadataParser.parseComicName(ch.name)
                        out.add(
                            LocalBook(id, base.title, ch.name, ch.uri.toString(), folder.treeUri, ItemType.TEXT, 1, lastModified = ch.lastModified)
                        )
                    }
                    ext in ArchiveParsing.imageExts -> {
                        if (lower.startsWith("cover.") || lower.startsWith("thumb.")) {
                            if (coverImg == null) coverImg = ch
                        } else {
                            imgs.add(ch)
                        }
                    }
                    lower == "comicinfo.xml" || lower == "info.json" -> {
                        if (metaFile == null || lower == "comicinfo.xml") metaFile = ch
                    }
                }
            }

            if (imgs.isNotEmpty() || coverImg != null) {
                val sorted = (if (imgs.isNotEmpty()) imgs else listOfNotNull(coverImg))
                    .sortedWith { a, b -> NaturalSort.compare(a.name, b.name) }
                val base = MetadataParser.parseComicName(dirName)
                val sidecar = metaFile?.let { mf ->
                    try {
                        val bytes = context.contentResolver.openInputStream(mf.uri)?.use { it.readBytes() }
                        if (bytes != null) {
                            if (mf.name.lowercase().endsWith(".xml")) MetadataParser.parseComicInfoXml(bytes)
                            else MetadataParser.parseInfoJson(bytes)
                        } else null
                    } catch (_: Exception) {
                        null
                    }
                }
                val merged = MetadataParser.mergeMeta(base, sidecar)
                val id = sha256Short(dirUri.toString())
                out.add(
                    LocalBook(
                        id = id,
                        title = merged.title.ifEmpty { dirName },
                        displayName = dirName,
                        uri = dirUri.toString(),
                        treeUri = folder.treeUri,
                        type = ItemType.COMIC_FOLDER,
                        pageCount = sorted.size,
                        author = merged.author,
                        summary = merged.summary,
                        language = merged.language,
                        tags = merged.tags,
                        coverRef = (coverImg ?: sorted.first()).uri.toString(),
                        lastModified = sorted.maxOfOrNull { it.lastModified } ?: 0L
                    )
                )
            }
        }

        walk(rootDocUri, folder.displayName, 0)
        return out.sortedWith { a, b -> NaturalSort.compare(a.title, b.title) }
    }
}
