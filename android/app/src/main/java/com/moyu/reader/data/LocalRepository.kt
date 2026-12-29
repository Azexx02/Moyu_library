package com.moyu.reader.data

import com.google.gson.Gson
import com.google.gson.GsonBuilder
import com.moyu.reader.model.AppSettings
import com.moyu.reader.model.BookmarkItem
import com.moyu.reader.model.LocalBook
import com.moyu.reader.model.LocalFolder
import com.moyu.reader.model.ReadingProgress
import com.moyu.reader.model.ServerProfile
import java.io.File
import java.nio.file.Files
import java.nio.file.StandardCopyOption
import java.util.UUID

data class PersistedState(
    val folders: List<LocalFolder> = emptyList(),
    val cachedBooks: List<LocalBook> = emptyList(),
    val offlineBooks: List<LocalBook> = emptyList(),
    val progress: Map<String, ReadingProgress> = emptyMap(),
    val favorites: Set<String> = emptySet(),
    val bookmarks: Map<String, List<BookmarkItem>> = emptyMap(),
    val servers: List<ServerProfile> = emptyList(),
    val activeServerId: String? = null,
    val settings: AppSettings = AppSettings()
)

class LocalRepository(private val stateFile: File) {
    private val gson: Gson = GsonBuilder().setPrettyPrinting().create()
    private val lock = Any()

    @Volatile
    var state: PersistedState = loadInternal()
        private set

    private fun loadInternal(): PersistedState {
        if (!stateFile.exists()) return PersistedState()
        return try {
            val raw = stateFile.readText(Charsets.UTF_8)
            fromJson(raw)
        } catch (_: Exception) {
            PersistedState()
        }
    }

    private fun saveInternal(next: PersistedState) {
        state = next
        stateFile.parentFile?.mkdirs()
        val tmp = File(stateFile.parentFile, "${stateFile.name}.tmp")
        tmp.writeText(toJson(next), Charsets.UTF_8)
        Files.move(tmp.toPath(), stateFile.toPath(), StandardCopyOption.REPLACE_EXISTING)
    }

    fun toJson(s: PersistedState): String = gson.toJson(s)

    @Suppress("USELESS_ELVIS")
    fun fromJson(raw: String): PersistedState {
        val parsed = gson.fromJson(raw, PersistedState::class.java) ?: PersistedState()
        return parsed.copy(
            folders = parsed.folders ?: emptyList(),
            cachedBooks = parsed.cachedBooks ?: emptyList(),
            offlineBooks = parsed.offlineBooks ?: emptyList(),
            progress = parsed.progress ?: emptyMap(),
            favorites = parsed.favorites ?: emptySet(),
            bookmarks = parsed.bookmarks ?: emptyMap(),
            servers = parsed.servers ?: emptyList(),
            settings = parsed.settings ?: AppSettings()
        )
    }

    fun addFolder(treeUri: String, displayName: String): LocalFolder = synchronized(lock) {
        val existing = state.folders.firstOrNull { it.treeUri == treeUri }
        if (existing != null) return existing
        val folder = LocalFolder(treeUri = treeUri, displayName = displayName)
        saveInternal(state.copy(folders = state.folders + folder))
        folder
    }

    fun removeFolder(treeUri: String) = synchronized(lock) {
        saveInternal(
            state.copy(
                folders = state.folders.filterNot { it.treeUri == treeUri },
                cachedBooks = state.cachedBooks.filterNot { it.treeUri == treeUri }
            )
        )
    }

    fun updateCachedBooks(books: List<LocalBook>) = synchronized(lock) {
        saveInternal(state.copy(cachedBooks = books))
    }

    fun upsertOfflineBook(book: LocalBook) = synchronized(lock) {
        val next = state.offlineBooks.filterNot { it.id == book.id } + book
        saveInternal(state.copy(offlineBooks = next))
    }

    fun removeOfflineBook(bookId: String) = synchronized(lock) {
        saveInternal(state.copy(offlineBooks = state.offlineBooks.filterNot { it.id == bookId }))
    }

    fun clearOfflineBooks() = synchronized(lock) {
        saveInternal(state.copy(offlineBooks = emptyList()))
    }

    fun saveProgress(bookId: String, page: Int, total: Int) = synchronized(lock) {
        val map = state.progress.toMutableMap()
        map[bookId] = ReadingProgress(bookId, page.coerceAtLeast(1), total.coerceAtLeast(1))
        saveInternal(state.copy(progress = map))
    }

    fun toggleFavorite(bookId: String): Boolean = synchronized(lock) {
        val next = state.favorites.toMutableSet()
        val added = if (next.contains(bookId)) {
            next.remove(bookId)
            false
        } else {
            next.add(bookId)
            true
        }
        saveInternal(state.copy(favorites = next))
        added
    }

    fun toggleBookmark(bookId: String, page: Int, note: String = ""): List<BookmarkItem> =
        synchronized(lock) {
            val all = state.bookmarks.toMutableMap()
            val cur = (all[bookId] ?: emptyList()).toMutableList()
            val idx = cur.indexOfFirst { it.page == page }
            if (idx >= 0) cur.removeAt(idx)
            else cur.add(BookmarkItem(page = page, note = note))
            cur.sortBy { it.page }
            all[bookId] = cur
            saveInternal(state.copy(bookmarks = all))
            cur
        }

    fun removeBookmark(bookId: String, page: Int): List<BookmarkItem> = synchronized(lock) {
        val all = state.bookmarks.toMutableMap()
        val cur = (all[bookId] ?: emptyList()).filterNot { it.page == page }
        all[bookId] = cur
        saveInternal(state.copy(bookmarks = all))
        cur
    }

    fun addOrUpdateServer(name: String, rawUrl: String, id: String? = null): ServerProfile =
        synchronized(lock) {
            val cleanUrl = normalizeServerUrl(rawUrl)
            val cleanName = name.trim().ifEmpty { cleanUrl }.take(60)
            val profile = ServerProfile(
                id = id ?: UUID.randomUUID().toString().take(8),
                name = cleanName,
                url = cleanUrl
            )
            val list = state.servers.toMutableList()
            val idx = list.indexOfFirst { it.id == profile.id }
            if (idx >= 0) list[idx] = profile else list.add(profile)
            val activeId = state.activeServerId ?: profile.id
            saveInternal(state.copy(servers = list, activeServerId = activeId))
            profile
        }

    fun removeServer(id: String) = synchronized(lock) {
        val list = state.servers.filterNot { it.id == id }
        val active = if (state.activeServerId == id) list.firstOrNull()?.id else state.activeServerId
        saveInternal(state.copy(servers = list, activeServerId = active))
    }

    fun setActiveServer(id: String) = synchronized(lock) {
        saveInternal(state.copy(activeServerId = id))
    }

    fun updateSettings(settings: AppSettings) = synchronized(lock) {
        saveInternal(state.copy(settings = settings))
    }

    companion object {
        fun normalizeServerUrl(raw: String): String {
            var s = raw.trim().trimEnd('/')
            require(s.isNotEmpty()) { "请输入服务器地址" }
            if (!s.startsWith("http://", true) && !s.startsWith("https://", true)) {
                s = "http://$s"
            }
            return s
        }
    }
}
