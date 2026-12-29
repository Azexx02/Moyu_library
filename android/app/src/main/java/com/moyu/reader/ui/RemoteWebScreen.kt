package com.moyu.reader.ui

import android.annotation.SuppressLint
import android.net.Uri
import android.webkit.CookieManager
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import androidx.activity.compose.BackHandler
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.LazyRow
import androidx.compose.foundation.lazy.items
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Add
import androidx.compose.material.icons.filled.Close
import androidx.compose.material.icons.filled.Delete
import androidx.compose.material.icons.filled.Download
import androidx.compose.material.icons.filled.Refresh
import androidx.compose.material.icons.filled.Settings
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.FilterChip
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Surface
import androidx.compose.material3.Tab
import androidx.compose.material3.TabRow
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.TopAppBar
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.viewinterop.AndroidView
import com.moyu.reader.data.OfflineCacheManager
import com.moyu.reader.data.sha256Short
import com.moyu.reader.model.DownloadStatus
import com.moyu.reader.model.DownloadTask
import com.moyu.reader.model.LocalBook
import com.moyu.reader.model.RemoteCatalogItem
import com.moyu.reader.model.ServerProfile
import com.moyu.reader.ui.theme.MoyuOrange
import java.net.URLEncoder

@OptIn(ExperimentalMaterial3Api::class)
@SuppressLint("SetJavaScriptEnabled")
@Composable
fun RemoteWebScreen(
    servers: List<ServerProfile>,
    activeServerId: String?,
    offlineBooks: List<LocalBook>,
    downloadTasks: List<DownloadTask>,
    cacheManager: OfflineCacheManager,
    onAddServer: (String, String) -> Unit,
    onRemoveServer: (String) -> Unit,
    onSelectServer: (String) -> Unit,
    onStartDownload: (url: String, cookie: String?, serverName: String, suggestedName: String?, contentDisposition: String?) -> Unit,
    onCancelDownload: (String) -> Unit,
    onDismissTask: (String) -> Unit,
    onDeleteOfflineBook: (LocalBook) -> Unit,
    onOpenOfflineBook: (LocalBook) -> Unit
) {
    val active = servers.firstOrNull { it.id == activeServerId } ?: servers.firstOrNull()
    var showManager by remember { mutableStateOf(false) }
    var showOfflineSheet by remember { mutableStateOf(false) }
    var webViewRef by remember { mutableStateOf<WebView?>(null) }
    var pendingFileCallback by remember { mutableStateOf<ValueCallback<Array<Uri>>?>(null) }

    val fileChooserLauncher = rememberLauncherForActivityResult(
        contract = ActivityResultContracts.OpenMultipleDocuments()
    ) { uris ->
        pendingFileCallback?.onReceiveValue(if (uris.isEmpty()) null else uris.toTypedArray())
        pendingFileCallback = null
    }

    BackHandler(enabled = webViewRef?.canGoBack() == true) {
        webViewRef?.goBack()
    }

    val activeTask = downloadTasks.firstOrNull { it.status == DownloadStatus.RUNNING }

    Scaffold(
        topBar = {
            TopAppBar(
                title = {
                    Text(
                        active?.name ?: "远程书房",
                        maxLines = 1,
                        overflow = TextOverflow.Ellipsis,
                        fontWeight = FontWeight.Bold
                    )
                },
                actions = {
                    if (active != null) {
                        IconButton(onClick = { showOfflineSheet = true }) {
                            Icon(Icons.Default.Download, contentDescription = "离线缓存")
                        }
                        IconButton(onClick = { webViewRef?.reload() }) {
                            Icon(Icons.Default.Refresh, contentDescription = "刷新")
                        }
                    }
                    IconButton(onClick = { showManager = true }) {
                        Icon(Icons.Default.Settings, contentDescription = "管理服务器")
                    }
                }
            )
        }
    ) { padding ->
        Column(
            modifier = Modifier
                .fillMaxSize()
                .padding(padding)
        ) {
            if (activeTask != null) {
                Surface(
                    color = MaterialTheme.colorScheme.surfaceVariant,
                    modifier = Modifier.fillMaxWidth()
                ) {
                    Column(modifier = Modifier.padding(horizontal = 12.dp, vertical = 6.dp)) {
                        Row(verticalAlignment = Alignment.CenterVertically) {
                            val mbDone = String.format("%.1f", activeTask.downloadedBytes / (1024f * 1024f))
                            val sizeLabel = if (activeTask.totalBytes > 0) {
                                val mbTotal = String.format("%.1f", activeTask.totalBytes / (1024f * 1024f))
                                "$mbDone / $mbTotal MB"
                            } else {
                                "$mbDone MB"
                            }
                            Text(
                                "正在离线缓存：${activeTask.title} ($sizeLabel)",
                                style = MaterialTheme.typography.labelSmall,
                                maxLines = 1,
                                overflow = TextOverflow.Ellipsis,
                                modifier = Modifier.weight(1f)
                            )
                            IconButton(
                                onClick = { onCancelDownload(activeTask.id) },
                                modifier = Modifier.size(24.dp)
                            ) {
                                Icon(Icons.Default.Close, contentDescription = "取消下载", modifier = Modifier.size(16.dp))
                            }
                        }
                        if (activeTask.totalBytes > 0) {
                            LinearProgressIndicator(
                                progress = (activeTask.downloadedBytes.toFloat() / activeTask.totalBytes).coerceIn(0f, 1f),
                                modifier = Modifier.fillMaxWidth(),
                                color = MoyuOrange
                            )
                        } else {
                            LinearProgressIndicator(
                                modifier = Modifier.fillMaxWidth(),
                                color = MoyuOrange
                            )
                        }
                    }
                }
            }

            if (active == null) {
                Column(
                    modifier = Modifier
                        .fillMaxSize()
                        .padding(28.dp),
                    horizontalAlignment = Alignment.CenterHorizontally,
                    verticalArrangement = Arrangement.Center
                ) {
                    Text("尚未添加远程 MoyuWeb 服务器", style = MaterialTheme.typography.titleMedium)
                    Spacer(Modifier.height(8.dp))
                    Text(
                        "添加你的 NAS / 家庭服务器地址后，可在此直接登录浏览并一键离线缓存到手机。",
                        color = MaterialTheme.colorScheme.onSurfaceVariant
                    )
                    Spacer(Modifier.height(18.dp))
                    Button(onClick = { showManager = true }) {
                        Icon(Icons.Default.Add, contentDescription = null)
                        Spacer(Modifier.width(6.dp))
                        Text("添加服务器")
                    }
                }
            } else {
                AndroidView(
                    modifier = Modifier.fillMaxSize(),
                    factory = { ctx ->
                        WebView(ctx).apply {
                            CookieManager.getInstance().setAcceptCookie(true)
                            CookieManager.getInstance().setAcceptThirdPartyCookies(this, true)
                            settings.apply {
                                javaScriptEnabled = true
                                domStorageEnabled = true
                                databaseEnabled = true
                                mixedContentMode = WebSettings.MIXED_CONTENT_ALWAYS_ALLOW
                                loadWithOverviewMode = true
                                useWideViewPort = true
                                builtInZoomControls = true
                                displayZoomControls = false
                            }
                            webViewClient = object : WebViewClient() {
                                override fun shouldOverrideUrlLoading(
                                    view: WebView?,
                                    request: WebResourceRequest?
                                ): Boolean = false
                            }
                            webChromeClient = object : WebChromeClient() {
                                override fun onShowFileChooser(
                                    webView: WebView?,
                                    filePathCallback: ValueCallback<Array<Uri>>?,
                                    fileChooserParams: FileChooserParams?
                                ): Boolean {
                                    pendingFileCallback?.onReceiveValue(null)
                                    pendingFileCallback = filePathCallback
                                    fileChooserLauncher.launch(arrayOf("*/*"))
                                    return true
                                }
                            }
                            setDownloadListener { url, _, contentDisposition, _, _ ->
                                val cookie = CookieManager.getInstance().getCookie(url)
                                onStartDownload(url, cookie, active.name, null, contentDisposition)
                            }
                            webViewRef = this
                            loadUrl(active.url)
                        }
                    },
                    update = { view ->
                        if (view.url.isNullOrEmpty() || !view.url!!.startsWith(active.url)) {
                            view.loadUrl(active.url)
                        }
                    }
                )
            }
        }
    }

    if (showOfflineSheet && active != null) {
        OfflineCacheDialog(
            server = active,
            offlineBooks = offlineBooks,
            downloadTasks = downloadTasks,
            cacheManager = cacheManager,
            onDismiss = { showOfflineSheet = false },
            onStartDownload = onStartDownload,
            onCancelDownload = onCancelDownload,
            onDismissTask = onDismissTask,
            onDeleteOfflineBook = onDeleteOfflineBook,
            onOpenOfflineBook = { book ->
                showOfflineSheet = false
                onOpenOfflineBook(book)
            }
        )
    }

    if (showManager) {
        var nameInput by remember { mutableStateOf("") }
        var urlInput by remember { mutableStateOf("") }
        AlertDialog(
            onDismissRequest = { showManager = false },
            title = { Text("管理远程服务器") },
            text = {
                Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    if (servers.isNotEmpty()) {
                        LazyColumn(modifier = Modifier.height(140.dp)) {
                            items(servers, key = { it.id }) { srv ->
                                Row(
                                    modifier = Modifier.fillMaxWidth().padding(vertical = 2.dp),
                                    verticalAlignment = Alignment.CenterVertically
                                ) {
                                    Column(modifier = Modifier.weight(1f)) {
                                        TextButton(onClick = {
                                            onSelectServer(srv.id)
                                            showManager = false
                                        }) {
                                            Text("${if (srv.id == active?.id) "● " else ""}${srv.name}", maxLines = 1)
                                        }
                                        Text(
                                            srv.url,
                                            style = MaterialTheme.typography.labelSmall,
                                            color = MaterialTheme.colorScheme.onSurfaceVariant,
                                            maxLines = 1,
                                            overflow = TextOverflow.Ellipsis,
                                            modifier = Modifier.padding(start = 12.dp)
                                        )
                                    }
                                    IconButton(onClick = { onRemoveServer(srv.id) }) {
                                        Icon(Icons.Default.Delete, contentDescription = "删除")
                                    }
                                }
                            }
                        }
                    }
                    OutlinedTextField(
                        value = nameInput,
                        onValueChange = { nameInput = it },
                        label = { Text("名称（如：家庭 NAS）") },
                        singleLine = true,
                        modifier = Modifier.fillMaxWidth()
                    )
                    OutlinedTextField(
                        value = urlInput,
                        onValueChange = { urlInput = it },
                        label = { Text("地址（如：http://192.168.1.100:8443）") },
                        singleLine = true,
                        modifier = Modifier.fillMaxWidth()
                    )
                }
            },
            confirmButton = {
                TextButton(onClick = {
                    val u = urlInput.trim()
                    if (u.isNotEmpty()) {
                        onAddServer(nameInput.trim(), u)
                        nameInput = ""
                        urlInput = ""
                    } else {
                        showManager = false
                    }
                }) { Text(if (urlInput.isNotBlank()) "添加" else "完成") }
            },
            dismissButton = {
                TextButton(onClick = { showManager = false }) { Text("关闭") }
            }
        )
    }
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
private fun OfflineCacheDialog(
    server: ServerProfile,
    offlineBooks: List<LocalBook>,
    downloadTasks: List<DownloadTask>,
    cacheManager: OfflineCacheManager,
    onDismiss: () -> Unit,
    onStartDownload: (url: String, cookie: String?, serverName: String, suggestedName: String?, contentDisposition: String?) -> Unit,
    onCancelDownload: (String) -> Unit,
    onDismissTask: (String) -> Unit,
    onDeleteOfflineBook: (LocalBook) -> Unit,
    onOpenOfflineBook: (LocalBook) -> Unit
) {
    var tab by remember { mutableIntStateOf(0) }
    var catalog by remember { mutableStateOf<List<RemoteCatalogItem>>(emptyList()) }
    var loading by remember { mutableStateOf(true) }
    var errText by remember { mutableStateOf<String?>(null) }

    val cachedIds = remember(offlineBooks) { offlineBooks.map { it.id }.toSet() }
    val cookie = remember(server.url) { CookieManager.getInstance().getCookie(server.url) }

    LaunchedEffect(server.url) {
        loading = true
        errText = null
        val res = cacheManager.fetchRemoteCatalog(server.url, cookie)
        res.onSuccess { catalog = it }
            .onFailure { errText = it.message ?: "读取失败" }
        loading = false
    }

    AlertDialog(
        onDismissRequest = onDismiss,
        title = { Text("离线缓存管理") },
        text = {
            Column(modifier = Modifier.fillMaxWidth()) {
                TabRow(selectedTabIndex = tab) {
                    Tab(selected = tab == 0, onClick = { tab = 0 }, text = { Text("当前书库") })
                    Tab(selected = tab == 1, onClick = { tab = 1 }, text = { Text("已缓存 (${offlineBooks.size})") })
                }
                Spacer(Modifier.height(10.dp))

                if (tab == 0) {
                    when {
                        loading -> {
                            Row(
                                modifier = Modifier.fillMaxWidth().padding(vertical = 24.dp),
                                horizontalArrangement = Arrangement.Center
                            ) {
                                CircularProgressIndicator(modifier = Modifier.size(24.dp), strokeWidth = 2.dp)
                            }
                        }
                        errText != null -> {
                            Text(errText!!, color = MaterialTheme.colorScheme.error, fontSize = 13.sp)
                        }
                        catalog.isEmpty() -> {
                            Text("当前远程书库没有可缓存的作品。", color = MaterialTheme.colorScheme.onSurfaceVariant)
                        }
                        else -> {
                            LazyColumn(
                                modifier = Modifier.height(300.dp),
                                verticalArrangement = Arrangement.spacedBy(8.dp)
                            ) {
                                items(catalog, key = { it.key }) { item ->
                                    val baseUrl = server.url.trimEnd('/')
                                    val dlUrl = if (item.docKind != null) {
                                        "$baseUrl/download/doc/${item.key}"
                                    } else {
                                        "$baseUrl/download/book/${item.key}?format=cbz"
                                    }
                                    val id = "off_${sha256Short(dlUrl)}"
                                    val already = id in cachedIds
                                    val task = downloadTasks.firstOrNull { it.id == id }
                                    Column(modifier = Modifier.fillMaxWidth()) {
                                        Row(verticalAlignment = Alignment.CenterVertically) {
                                            Column(modifier = Modifier.weight(1f)) {
                                                Text(item.name, maxLines = 1, overflow = TextOverflow.Ellipsis, fontWeight = FontWeight.Medium, fontSize = 13.sp)
                                                Text(
                                                    if (item.docKind != null) item.docKind.uppercase() else "${item.pageCount}P",
                                                    style = MaterialTheme.typography.labelSmall,
                                                    color = MaterialTheme.colorScheme.onSurfaceVariant
                                                )
                                            }
                                            when {
                                                task?.status == DownloadStatus.RUNNING -> {
                                                    TextButton(onClick = { onCancelDownload(id) }) { Text("取消") }
                                                }
                                                already -> {
                                                    Text("已缓存", color = MoyuOrange, fontSize = 12.sp, modifier = Modifier.padding(horizontal = 8.dp))
                                                }
                                                else -> {
                                                    TextButton(onClick = {
                                                        val suggest = if (item.docKind != null) item.name else "${item.name}.cbz"
                                                        onStartDownload(dlUrl, cookie, server.name, suggest, null)
                                                    }) { Text("缓存") }
                                                }
                                            }
                                        }
                                        if (item.bakedLangs.isNotEmpty()) {
                                            LazyRow(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                                                items(item.bakedLangs) { lang ->
                                                    val enc = URLEncoder.encode(lang, "UTF-8")
                                                    val vUrl = "$baseUrl/variants/${item.key}/export?lang=$enc"
                                                    val vid = "off_${sha256Short(vUrl)}"
                                                    val vDone = vid in cachedIds
                                                    FilterChip(
                                                        selected = vDone,
                                                        onClick = {
                                                            if (!vDone) {
                                                                onStartDownload(vUrl, cookie, server.name, "${item.name} [$lang].cbz", null)
                                                            }
                                                        },
                                                        label = { Text(if (vDone) "$lang ✓" else "缓存 $lang", fontSize = 11.sp) }
                                                    )
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                } else {
                    if (offlineBooks.isEmpty()) {
                        Text("还没有已缓存的远程书籍。", color = MaterialTheme.colorScheme.onSurfaceVariant)
                    } else {
                        LazyColumn(
                            modifier = Modifier.height(300.dp),
                            verticalArrangement = Arrangement.spacedBy(8.dp)
                        ) {
                            items(offlineBooks, key = { it.id }) { book ->
                                Row(
                                    modifier = Modifier.fillMaxWidth(),
                                    verticalAlignment = Alignment.CenterVertically
                                ) {
                                    Column(modifier = Modifier.weight(1f)) {
                                        Text(book.title, maxLines = 1, overflow = TextOverflow.Ellipsis, fontWeight = FontWeight.Medium, fontSize = 13.sp)
                                        val sizeMb = String.format("%.1f MB", book.fileSizeBytes / (1024f * 1024f))
                                        Text(
                                            "${book.sourceLabel.ifEmpty { "远程" }} · $sizeMb",
                                            style = MaterialTheme.typography.labelSmall,
                                            color = MaterialTheme.colorScheme.onSurfaceVariant
                                        )
                                    }
                                    TextButton(onClick = { onOpenOfflineBook(book) }) { Text("阅读") }
                                    IconButton(onClick = { onDeleteOfflineBook(book) }) {
                                        Icon(Icons.Default.Delete, contentDescription = "删除缓存")
                                    }
                                }
                            }
                        }
                    }
                }

                val failedTasks = downloadTasks.filter { it.status == DownloadStatus.FAILED }
                if (failedTasks.isNotEmpty()) {
                    Spacer(Modifier.height(6.dp))
                    failedTasks.take(2).forEach { ft ->
                        Row(verticalAlignment = Alignment.CenterVertically) {
                            Text(
                                "失败：${ft.title} (${ft.error ?: ""})",
                                color = MaterialTheme.colorScheme.error,
                                fontSize = 11.sp,
                                maxLines = 1,
                                overflow = TextOverflow.Ellipsis,
                                modifier = Modifier.weight(1f)
                            )
                            TextButton(onClick = { onDismissTask(ft.id) }) { Text("忽略", fontSize = 11.sp) }
                        }
                    }
                }
            }
        },
        confirmButton = {
            TextButton(onClick = onDismiss) { Text("关闭") }
        }
    )
}
