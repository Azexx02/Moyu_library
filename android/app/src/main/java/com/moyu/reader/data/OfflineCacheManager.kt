package com.moyu.reader.data

import android.content.Context
import android.net.Uri
import com.google.gson.JsonParser
import com.moyu.reader.model.DownloadStatus
import com.moyu.reader.model.DownloadTask
import com.moyu.reader.model.LocalBook
import com.moyu.reader.model.RemoteCatalogItem
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.io.File
import java.io.FileOutputStream
import java.net.HttpURLConnection
import java.net.URL
import java.net.URLDecoder
import java.nio.file.Files
import java.nio.file.StandardCopyOption
import java.util.concurrent.ConcurrentHashMap

object OfflineCacheParsing {
    private val rfc5987Regex = Regex("filename\\*\\s*=\\s*UTF-8''([^;\\r\\n]+)", RegexOption.IGNORE_CASE)
    private val plainFilenameRegex = Regex("filename\\s*=\\s*\"?([^;\"]+)\"?", RegexOption.IGNORE_CASE)
    private val badFilenameChars = Regex("[\\\\/:*?\"<>|\\u0000-\\u001F]+")

    fun sanitizeFilename(raw: String, fallback: String = "download.cbz"): String {
        val base = raw.substringAfterLast('/').substringAfterLast('\\').trim()
        val cleaned = badFilenameChars.replace(base, "_").trim(' ', '.')
        return if (cleaned.isEmpty() || cleaned == "." || cleaned == "..") fallback else cleaned.take(180)
    }

    fun parseContentDispositionFilename(header: String?, fallbackUrl: String): String {
        if (!header.isNullOrBlank()) {
            rfc5987Regex.find(header)?.groupValues?.get(1)?.let { encoded ->
                val decoded = try {
                    URLDecoder.decode(encoded.trim(), "UTF-8")
                } catch (_: Exception) {
                    encoded.trim()
                }
                if (decoded.isNotBlank()) return sanitizeFilename(decoded)
            }
            plainFilenameRegex.find(header)?.groupValues?.get(1)?.let { plain ->
                if (plain.isNotBlank()) return sanitizeFilename(plain)
            }
        }
        val tail = fallbackUrl.substringBefore('?').substringAfterLast('/')
        return sanitizeFilename(tail, "download.cbz")
    }

    fun parseRemoteBooksJson(rawJson: String): List<RemoteCatalogItem> {
        val root = JsonParser.parseString(rawJson).asJsonObject
        val variantsObj = root.getAsJsonObject("variants")
        val itemsArr = root.getAsJsonArray("items") ?: return emptyList()
        val out = mutableListOf<RemoteCatalogItem>()
        for (el in itemsArr) {
            if (!el.isJsonArray) continue
            val arr = el.asJsonArray
            if (arr.size() < 3) continue
            val key = arr[0].asString
            val name = arr[1].asString
            val pageCount = if (arr[2].isJsonPrimitive) arr[2].asInt else 0
            val docKind = if (arr.size() > 3 && arr[3].isJsonPrimitive && !arr[3].isJsonNull) {
                arr[3].asString
            } else null

            val bakedLangs = mutableListOf<String>()
            if (docKind == null && variantsObj != null && variantsObj.has(key)) {
                val varArr = variantsObj.getAsJsonArray(key)
                if (varArr != null) {
                    for (ve in varArr) {
                        if (!ve.isJsonObject) continue
                        val vo = ve.asJsonObject
                        val renderMode = vo.get("render_mode")?.takeIf { it.isJsonPrimitive }?.asString ?: "lama"
                        val donePages = vo.get("done_pages")?.takeIf { it.isJsonPrimitive }?.asInt ?: 0
                        val lang = vo.get("lang")?.takeIf { it.isJsonPrimitive }?.asString ?: ""
                        if (renderMode != "bubble" && donePages > 0 && lang.isNotBlank()) {
                            bakedLangs.add(lang)
                        }
                    }
                }
            }
            out.add(RemoteCatalogItem(key, name, pageCount, docKind, bakedLangs))
        }
        return out
    }
}

class OfflineCacheManager(
    context: Context,
    private val repo: LocalRepository,
    private val engine: ArchiveAndDocEngine
) {
    private val offlineDir = File(context.filesDir, "offline_cache").apply { mkdirs() }
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private val jobs = ConcurrentHashMap<String, Job>()

    private val _tasks = MutableStateFlow<List<DownloadTask>>(emptyList())
    val tasks: StateFlow<List<DownloadTask>> = _tasks.asStateFlow()

    fun offlineSizeBytes(): Long =
        offlineDir.listFiles()?.sumOf { if (it.isFile) it.length() else 0L } ?: 0L

    fun cancelDownload(taskId: String) {
        jobs.remove(taskId)?.cancel()
        updateTask(taskId) { it.copy(status = DownloadStatus.CANCELLED) }
    }

    fun dismissTask(taskId: String) {
        _tasks.value = _tasks.value.filterNot { it.id == taskId }
    }

    private fun updateTask(id: String, transform: (DownloadTask) -> DownloadTask) {
        _tasks.value = _tasks.value.map { if (it.id == id) transform(it) else it }
    }

    fun enqueueDownload(
        url: String,
        cookie: String?,
        serverName: String,
        suggestedName: String? = null,
        contentDisposition: String? = null,
        onComplete: (LocalBook) -> Unit = {}
    ): String {
        val taskId = "off_${sha256Short(url)}"
        if (jobs.containsKey(taskId)) return taskId

        val initialTitle = suggestedName?.takeIf { it.isNotBlank() }
            ?: OfflineCacheParsing.parseContentDispositionFilename(contentDisposition, url)
        val newTask = DownloadTask(id = taskId, title = initialTitle, url = url)
        _tasks.value = listOf(newTask) + _tasks.value.filterNot { it.id == taskId }

        val job = scope.launch {
            var partFile: File? = null
            try {
                val conn = (URL(url).openConnection() as HttpURLConnection).apply {
                    connectTimeout = 15_000
                    readTimeout = 30_000
                    instanceFollowRedirects = true
                    if (!cookie.isNullOrBlank()) setRequestProperty("Cookie", cookie)
                }
                val code = conn.responseCode
                if (code != HttpURLConnection.HTTP_OK) {
                    throw IllegalStateException("服务器返回 HTTP $code")
                }
                val ctype = (conn.contentType ?: "").lowercase()
                if (ctype.contains("application/json") || ctype.contains("text/html")) {
                    throw IllegalStateException("下载失败（未登录或文件不可用）")
                }
                val cd = conn.getHeaderField("Content-Disposition") ?: contentDisposition
                val resolvedName = OfflineCacheParsing.parseContentDispositionFilename(cd, url)
                val ext = ArchiveParsing.extOf(resolvedName).ifEmpty {
                    when {
                        ctype.contains("pdf") -> ".pdf"
                        ctype.contains("epub") -> ".epub"
                        ctype.contains("text/plain") -> ".txt"
                        else -> ".cbz"
                    }
                }
                val finalTitle = if (suggestedName.isNullOrBlank()) resolvedName else suggestedName
                val totalBytes = conn.contentLengthLong
                updateTask(taskId) { it.copy(title = finalTitle, totalBytes = totalBytes) }

                val tmp = File(offlineDir, "$taskId$ext.part")
                partFile = tmp
                val dest = File(offlineDir, "$taskId$ext")

                conn.inputStream.use { input ->
                    FileOutputStream(tmp).use { output ->
                        val buf = ByteArray(32 * 1024)
                        var downloaded = 0L
                        var lastEmit = 0L
                        while (true) {
                            coroutineContext.ensureActive()
                            val n = input.read(buf)
                            if (n <= 0) break
                            output.write(buf, 0, n)
                            downloaded += n
                            val now = System.currentTimeMillis()
                            if (now - lastEmit >= 120L) {
                                lastEmit = now
                                updateTask(taskId) { it.copy(downloadedBytes = downloaded) }
                            }
                        }
                        updateTask(taskId) { it.copy(downloadedBytes = downloaded) }
                    }
                }
                Files.move(tmp.toPath(), dest.toPath(), StandardCopyOption.REPLACE_EXISTING)
                partFile = null

                val book = engine.inspectLocalFile(
                    file = dest,
                    serverName = serverName,
                    displayTitle = finalTitle,
                    stableId = taskId
                ) ?: throw IllegalStateException("已下载但无法解析该文件格式")

                repo.upsertOfflineBook(book)
                updateTask(taskId) { it.copy(status = DownloadStatus.DONE, totalBytes = dest.length(), downloadedBytes = dest.length()) }
                withContext(Dispatchers.Main) { onComplete(book) }
            } catch (ce: CancellationException) {
                partFile?.delete()
                updateTask(taskId) { it.copy(status = DownloadStatus.CANCELLED) }
            } catch (e: Exception) {
                partFile?.delete()
                updateTask(taskId) { it.copy(status = DownloadStatus.FAILED, error = e.message ?: "下载失败") }
            } finally {
                jobs.remove(taskId)
            }
        }
        jobs[taskId] = job
        return taskId
    }

    suspend fun fetchRemoteCatalog(
        serverUrl: String,
        cookie: String?
    ): Result<List<RemoteCatalogItem>> = withContext(Dispatchers.IO) {
        try {
            val endpoint = "${serverUrl.trimEnd('/')}/books?start=0"
            val conn = (URL(endpoint).openConnection() as HttpURLConnection).apply {
                connectTimeout = 10_000
                readTimeout = 20_000
                if (!cookie.isNullOrBlank()) setRequestProperty("Cookie", cookie)
            }
            val code = conn.responseCode
            if (code == 401) return@withContext Result.failure(IllegalStateException("请先在网页中登录账号"))
            if (code == 428) return@withContext Result.failure(IllegalStateException("请先在网页中连接一个书库"))
            if (code != HttpURLConnection.HTTP_OK) {
                return@withContext Result.failure(IllegalStateException("读取远程书库失败（HTTP $code）"))
            }
            val body = conn.inputStream.bufferedReader(Charsets.UTF_8).use { it.readText() }
            Result.success(OfflineCacheParsing.parseRemoteBooksJson(body))
        } catch (e: Exception) {
            Result.failure(e)
        }
    }

    fun deleteOfflineBook(book: LocalBook) {
        try {
            val uri = Uri.parse(book.uri)
            if (uri.scheme.equals("file", ignoreCase = true) && !uri.path.isNullOrEmpty()) {
                File(uri.path!!).delete()
            }
        } catch (_: Exception) {
        }
        repo.removeOfflineBook(book.id)
    }

    fun clearAllOfflineBooks() {
        jobs.values.forEach { it.cancel() }
        jobs.clear()
        offlineDir.listFiles()?.forEach { it.delete() }
        repo.clearOfflineBooks()
        _tasks.value = emptyList()
    }
}
