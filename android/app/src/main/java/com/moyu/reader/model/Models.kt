package com.moyu.reader.model

enum class ItemType(val label: String) {
    COMIC_FOLDER("漫画"),
    COMIC_CBZ("CBZ"),
    PDF("PDF"),
    EPUB("EPUB"),
    TEXT("文本");

    val isComic: Boolean get() = this == COMIC_FOLDER || this == COMIC_CBZ
}

data class LocalFolder(
    val treeUri: String,
    val displayName: String,
    val addedAt: Long = System.currentTimeMillis()
)

data class LocalBook(
    val id: String,
    val title: String,
    val displayName: String,
    val uri: String,
    val treeUri: String? = null,
    val type: ItemType,
    val pageCount: Int,
    val author: String = "",
    val summary: String = "",
    val language: String = "",
    val tags: List<String> = emptyList(),
    val coverRef: String? = null,
    val lastModified: Long = 0L,
    val sourceLabel: String = "",
    val fileSizeBytes: Long = 0L
) {
    val isOfflineCache: Boolean get() = treeUri?.startsWith("offline://") == true
}

data class ReadingProgress(
    val bookId: String,
    val page: Int,
    val total: Int,
    val updatedAt: Long = System.currentTimeMillis()
)

data class BookmarkItem(
    val page: Int,
    val note: String = "",
    val createdAt: Long = System.currentTimeMillis()
)

data class ServerProfile(
    val id: String,
    val name: String,
    val url: String
)

enum class ThemeMode(val label: String) {
    SYSTEM("跟随系统"),
    LIGHT("浅色"),
    DARK("夜间")
}

enum class ReadDirection(val label: String) {
    RTL("右翻左"),
    LTR("左翻右"),
    WEBTOON("条漫")
}

data class AppSettings(
    val themeMode: ThemeMode = ThemeMode.SYSTEM,
    val defaultDirection: ReadDirection = ReadDirection.RTL,
    val volumeKeyTurn: Boolean = true,
    val keepScreenOn: Boolean = true,
    val warmFilter: Float = 0f,
    val brightness: Float = 1f,
    val textFontSizeSp: Float = 18f,
    val textTheme: Int = 0
)

data class EpubChapter(
    val title: String,
    val text: String
)

data class ParsedMeta(
    val title: String = "",
    val author: String = "",
    val summary: String = "",
    val language: String = "",
    val tags: List<String> = emptyList()
)

data class ComicPageRef(
    val name: String,
    val uriOrEntry: String
)

data class RemoteCatalogItem(
    val key: String,
    val name: String,
    val pageCount: Int,
    val docKind: String?,
    val bakedLangs: List<String>
)

enum class DownloadStatus {
    RUNNING, DONE, FAILED, CANCELLED
}

data class DownloadTask(
    val id: String,
    val title: String,
    val url: String,
    val downloadedBytes: Long = 0L,
    val totalBytes: Long = -1L,
    val status: DownloadStatus = DownloadStatus.RUNNING,
    val error: String? = null
)
