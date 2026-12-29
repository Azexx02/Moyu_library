package com.moyu.reader

import android.content.Intent
import android.net.Uri
import android.os.Bundle
import android.provider.DocumentsContract
import android.view.KeyEvent
import android.view.WindowManager
import android.widget.Toast
import androidx.activity.ComponentActivity
import androidx.activity.compose.BackHandler
import androidx.activity.compose.setContent
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.padding
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Cloud
import androidx.compose.material.icons.filled.MenuBook
import androidx.compose.material.icons.filled.Settings
import androidx.compose.material3.Icon
import androidx.compose.material3.NavigationBar
import androidx.compose.material3.NavigationBarItem
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Text
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.lifecycle.lifecycleScope
import com.moyu.reader.data.ArchiveAndDocEngine
import com.moyu.reader.data.LocalRepository
import com.moyu.reader.data.OfflineCacheManager
import com.moyu.reader.model.ItemType
import com.moyu.reader.model.LocalBook
import com.moyu.reader.ui.ComicReaderScreen
import com.moyu.reader.ui.LocalLibraryScreen
import com.moyu.reader.ui.PdfReaderScreen
import com.moyu.reader.ui.RemoteWebScreen
import com.moyu.reader.ui.SettingsScreen
import com.moyu.reader.ui.TextReaderScreen
import com.moyu.reader.ui.theme.MoyuReaderTheme
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.io.File

class MainActivity : ComponentActivity() {
    private lateinit var repo: LocalRepository
    private lateinit var engine: ArchiveAndDocEngine
    private lateinit var cacheManager: OfflineCacheManager
    private val volumeEvents = MutableSharedFlow<Int>(extraBufferCapacity = 8)
    private var isReadingComic = false

    private var onStateChanged: (() -> Unit)? = null
    private var onOpenBookRequest: ((LocalBook) -> Unit)? = null

    private val pickFolderLauncher = registerForActivityResult(
        ActivityResultContracts.OpenDocumentTree()
    ) { uri ->
        if (uri != null) {
            try {
                contentResolver.takePersistableUriPermission(
                    uri,
                    Intent.FLAG_GRANT_READ_URI_PERMISSION
                )
            } catch (_: SecurityException) {
            }
            val name = resolveTreeDisplayName(uri)
            repo.addFolder(uri.toString(), name)
            onStateChanged?.invoke()
            triggerScanAll()
        }
    }

    private val pickSingleFileLauncher = registerForActivityResult(
        ActivityResultContracts.OpenDocument()
    ) { uri ->
        if (uri != null) {
            try {
                contentResolver.takePersistableUriPermission(
                    uri,
                    Intent.FLAG_GRANT_READ_URI_PERMISSION
                )
            } catch (_: SecurityException) {
            }
            openSingleFileUri(uri)
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        repo = LocalRepository(File(filesDir, "moyu_mobile_state.json"))
        engine = ArchiveAndDocEngine(applicationContext)
        cacheManager = OfflineCacheManager(applicationContext, repo, engine)

        setContent {
            var state by remember { mutableStateOf(repo.state) }
            var selectedTab by remember { mutableIntStateOf(0) }
            var activeBook by remember { mutableStateOf<LocalBook?>(null) }
            var isScanning by remember { mutableStateOf(false) }
            val scope = rememberCoroutineScope()

            fun syncState() {
                state = repo.state
            }

            onStateChanged = { syncState() }
            onOpenBookRequest = { book -> activeBook = book }

            LaunchedEffect(activeBook, state.settings.keepScreenOn) {
                val comicOpen = activeBook?.type?.isComic == true
                isReadingComic = comicOpen
                if (activeBook != null && state.settings.keepScreenOn) {
                    window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
                } else {
                    window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
                }
            }

            fun refreshAll() {
                if (isScanning || repo.state.folders.isEmpty()) return
                isScanning = true
                scope.launch {
                    val scanned = withContext(Dispatchers.IO) {
                        repo.state.folders.flatMap { engine.scanFolderTree(it) }
                    }
                    repo.updateCachedBooks(scanned)
                    syncState()
                    isScanning = false
                }
            }

            LaunchedEffect(Unit) {
                handleIncomingIntent(intent)
                if (repo.state.folders.isNotEmpty() && repo.state.cachedBooks.isEmpty()) {
                    refreshAll()
                }
            }

            MoyuReaderTheme(themeMode = state.settings.themeMode) {
                val opened = activeBook
                if (opened != null) {
                    BackHandler { activeBook = null }
                    val savedPage = state.progress[opened.id]?.page ?: 1
                    when (opened.type) {
                        ItemType.COMIC_FOLDER, ItemType.COMIC_CBZ -> {
                            ComicReaderScreen(
                                book = opened,
                                initialPage = savedPage,
                                initialDirection = state.settings.defaultDirection,
                                initialBrightness = state.settings.brightness,
                                initialWarmFilter = state.settings.warmFilter,
                                bookmarks = state.bookmarks[opened.id] ?: emptyList(),
                                volumeEvents = volumeEvents,
                                engine = engine,
                                onProgress = { p, total ->
                                    repo.saveProgress(opened.id, p, total)
                                    syncState()
                                },
                                onToggleBookmark = { p ->
                                    repo.toggleBookmark(opened.id, p)
                                    syncState()
                                },
                                onDisplayChanged = { br, warm, dir ->
                                    repo.updateSettings(
                                        repo.state.settings.copy(
                                            brightness = br,
                                            warmFilter = warm,
                                            defaultDirection = dir
                                        )
                                    )
                                    syncState()
                                },
                                onClose = { activeBook = null }
                            )
                        }
                        ItemType.PDF -> {
                            PdfReaderScreen(
                                book = opened,
                                initialPage = savedPage,
                                engine = engine,
                                onProgress = { p, total ->
                                    repo.saveProgress(opened.id, p, total)
                                    syncState()
                                },
                                onClose = { activeBook = null }
                            )
                        }
                        ItemType.EPUB, ItemType.TEXT -> {
                            TextReaderScreen(
                                book = opened,
                                initialChapter = savedPage,
                                initialFontSize = state.settings.textFontSizeSp,
                                initialTheme = state.settings.textTheme,
                                engine = engine,
                                onProgress = { p, total ->
                                    repo.saveProgress(opened.id, p, total)
                                    syncState()
                                },
                                onStyleChanged = { fs, themeIdx ->
                                    repo.updateSettings(
                                        repo.state.settings.copy(
                                            textFontSizeSp = fs,
                                            textTheme = themeIdx
                                        )
                                    )
                                    syncState()
                                },
                                onClose = { activeBook = null }
                            )
                        }
                    }
                } else {
                    Scaffold(
                        bottomBar = {
                            NavigationBar {
                                NavigationBarItem(
                                    selected = selectedTab == 0,
                                    onClick = { selectedTab = 0 },
                                    icon = { Icon(Icons.Default.MenuBook, contentDescription = null) },
                                    label = { Text("本地书房") }
                                )
                                NavigationBarItem(
                                    selected = selectedTab == 1,
                                    onClick = { selectedTab = 1 },
                                    icon = { Icon(Icons.Default.Cloud, contentDescription = null) },
                                    label = { Text("远程书房") }
                                )
                                NavigationBarItem(
                                    selected = selectedTab == 2,
                                    onClick = { selectedTab = 2 },
                                    icon = { Icon(Icons.Default.Settings, contentDescription = null) },
                                    label = { Text("设置") }
                                )
                            }
                        }
                    ) { innerPadding ->
                        Box(modifier = Modifier.padding(innerPadding)) {
                            when (selectedTab) {
                                0 -> {
                                    val combined = remember(state.offlineBooks, state.cachedBooks) {
                                        (state.offlineBooks + state.cachedBooks).distinctBy { it.id }
                                    }
                                    LocalLibraryScreen(
                                        folders = state.folders,
                                        books = combined,
                                        progressMap = state.progress,
                                        favorites = state.favorites,
                                        isScanning = isScanning,
                                        engine = engine,
                                        onAddFolder = { pickFolderLauncher.launch(null) },
                                        onOpenSingleFile = {
                                            pickSingleFileLauncher.launch(arrayOf("*/*"))
                                        },
                                        onRemoveFolder = { uri ->
                                            repo.removeFolder(uri)
                                            syncState()
                                        },
                                        onRefresh = { refreshAll() },
                                        onOpenBook = { activeBook = it },
                                        onToggleFavorite = { id ->
                                            repo.toggleFavorite(id)
                                            syncState()
                                        }
                                    )
                                }
                                1 -> {
                                    val dlTasks by cacheManager.tasks.collectAsState()
                                    RemoteWebScreen(
                                        servers = state.servers,
                                        activeServerId = state.activeServerId,
                                        offlineBooks = state.offlineBooks,
                                        downloadTasks = dlTasks,
                                        cacheManager = cacheManager,
                                        onAddServer = { name, url ->
                                            try {
                                                repo.addOrUpdateServer(name, url)
                                                syncState()
                                            } catch (e: Exception) {
                                                Toast.makeText(this@MainActivity, e.message, Toast.LENGTH_SHORT).show()
                                            }
                                        },
                                        onRemoveServer = { id ->
                                            repo.removeServer(id)
                                            syncState()
                                        },
                                        onSelectServer = { id ->
                                            repo.setActiveServer(id)
                                            syncState()
                                        },
                                        onStartDownload = { url, cookie, srvName, suggested, cd ->
                                            cacheManager.enqueueDownload(
                                                url = url,
                                                cookie = cookie,
                                                serverName = srvName,
                                                suggestedName = suggested,
                                                contentDisposition = cd,
                                                onComplete = { saved ->
                                                    syncState()
                                                    Toast.makeText(this@MainActivity, "已离线缓存：${saved.title}", Toast.LENGTH_SHORT).show()
                                                }
                                            )
                                        },
                                        onCancelDownload = { cacheManager.cancelDownload(it) },
                                        onDismissTask = { cacheManager.dismissTask(it) },
                                        onDeleteOfflineBook = { book ->
                                            cacheManager.deleteOfflineBook(book)
                                            syncState()
                                        },
                                        onOpenOfflineBook = { book -> activeBook = book }
                                    )
                                }
                                2 -> SettingsScreen(
                                    settings = state.settings,
                                    cacheBytes = engine.cacheSizeBytes(),
                                    offlineBytes = cacheManager.offlineSizeBytes(),
                                    offlineCount = state.offlineBooks.size,
                                    onUpdateSettings = { next ->
                                        repo.updateSettings(next)
                                        syncState()
                                    },
                                    onClearCache = {
                                        engine.clearCache()
                                        engine.cacheSizeBytes()
                                    },
                                    onClearOfflineCache = {
                                        cacheManager.clearAllOfflineBooks()
                                        syncState()
                                        cacheManager.offlineSizeBytes()
                                    }
                                )
                            }
                        }
                    }
                }
            }
        }
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        handleIncomingIntent(intent)
    }

    override fun dispatchKeyEvent(event: KeyEvent): Boolean {
        if (isReadingComic && repo.state.settings.volumeKeyTurn) {
            if (event.action == KeyEvent.ACTION_DOWN) {
                when (event.keyCode) {
                    KeyEvent.KEYCODE_VOLUME_DOWN -> {
                        volumeEvents.tryEmit(1)
                        return true
                    }
                    KeyEvent.KEYCODE_VOLUME_UP -> {
                        volumeEvents.tryEmit(-1)
                        return true
                    }
                }
            } else if (event.keyCode == KeyEvent.KEYCODE_VOLUME_DOWN || event.keyCode == KeyEvent.KEYCODE_VOLUME_UP) {
                return true
            }
        }
        return super.dispatchKeyEvent(event)
    }

    private fun handleIncomingIntent(intent: Intent?) {
        if (intent?.action == Intent.ACTION_VIEW) {
            intent.data?.let { openSingleFileUri(it) }
        }
    }

    private fun openSingleFileUri(uri: Uri) {
        lifecycleScope.launch {
            val book = withContext(Dispatchers.IO) { engine.inspectSingleFileUri(uri) }
            if (book != null) {
                onOpenBookRequest?.invoke(book)
            } else {
                Toast.makeText(this@MainActivity, "不支持或无法打开此文件", Toast.LENGTH_SHORT).show()
            }
        }
    }

    private fun triggerScanAll() {
        lifecycleScope.launch {
            val scanned = withContext(Dispatchers.IO) {
                repo.state.folders.flatMap { engine.scanFolderTree(it) }
            }
            repo.updateCachedBooks(scanned)
            onStateChanged?.invoke()
        }
    }

    private fun resolveTreeDisplayName(treeUri: Uri): String {
        return try {
            val docId = DocumentsContract.getTreeDocumentId(treeUri)
            docId.substringAfterLast(':').substringAfterLast('/').ifEmpty { "本地目录" }
        } catch (_: Exception) {
            "本地目录"
        }
    }
}
