package com.moyu.reader.ui

import android.app.Activity
import android.graphics.Bitmap
import android.util.LruCache
import androidx.compose.animation.AnimatedVisibility
import androidx.compose.animation.fadeIn
import androidx.compose.animation.fadeOut
import androidx.compose.foundation.ExperimentalFoundationApi
import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.gestures.detectTapGestures
import androidx.compose.foundation.gestures.detectTransformGestures
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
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
import androidx.compose.foundation.lazy.itemsIndexed
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.pager.HorizontalPager
import androidx.compose.foundation.pager.rememberPagerState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.ArrowBack
import androidx.compose.material.icons.filled.Bookmark
import androidx.compose.material.icons.filled.Bookmarks
import androidx.compose.material.icons.filled.Tune
import androidx.compose.material.icons.outlined.BookmarkBorder
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Slider
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableFloatStateOf
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalLayoutDirection
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.LayoutDirection
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import com.moyu.reader.data.ArchiveAndDocEngine
import com.moyu.reader.model.BookmarkItem
import com.moyu.reader.model.ComicPageRef
import com.moyu.reader.model.LocalBook
import com.moyu.reader.model.ReadDirection
import com.moyu.reader.ui.theme.MoyuOrange
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

@OptIn(ExperimentalFoundationApi::class)
@Composable
fun ComicReaderScreen(
    book: LocalBook,
    initialPage: Int,
    initialDirection: ReadDirection,
    initialBrightness: Float,
    initialWarmFilter: Float,
    bookmarks: List<BookmarkItem>,
    volumeEvents: SharedFlow<Int>,
    engine: ArchiveAndDocEngine,
    onProgress: (Int, Int) -> Unit,
    onToggleBookmark: (Int) -> Unit,
    onDisplayChanged: (Float, Float, ReadDirection) -> Unit,
    onClose: () -> Unit
) {
    val context = LocalContext.current
    val scope = rememberCoroutineScope()

    var pages by remember(book.id) { mutableStateOf<List<ComicPageRef>>(emptyList()) }
    var loadingList by remember(book.id) { mutableStateOf(true) }
    var errorMsg by remember(book.id) { mutableStateOf<String?>(null) }

    var direction by remember { mutableStateOf(initialDirection) }
    var brightness by remember { mutableFloatStateOf(initialBrightness) }
    var warmFilter by remember { mutableFloatStateOf(initialWarmFilter) }
    var showChrome by remember { mutableStateOf(true) }
    var showDisplay by remember { mutableStateOf(false) }
    var showBookmarks by remember { mutableStateOf(false) }
    var showJump by remember { mutableStateOf(false) }
    var currentPage by remember { mutableIntStateOf(initialPage.coerceAtLeast(1)) }

    val bitmapCache = remember(book.id) {
        object : LruCache<Int, Bitmap>(48 * 1024) {
            override fun sizeOf(key: Int, value: Bitmap): Int = (value.byteCount / 1024).coerceAtLeast(1)
        }
    }

    LaunchedEffect(book.id) {
        loadingList = true
        errorMsg = null
        val loaded = withContext(Dispatchers.IO) {
            try {
                engine.listComicPages(book)
            } catch (e: Exception) {
                errorMsg = e.message ?: "读取漫画失败"
                emptyList()
            }
        }
        pages = loaded
        loadingList = false
        if (loaded.isNotEmpty()) {
            currentPage = currentPage.coerceIn(1, loaded.size)
        }
    }

    // Immersive system bars toggle
    DisposableEffect(showChrome) {
        val window = (context as? Activity)?.window
        if (window != null) {
            val ctrl = WindowCompat.getInsetsController(window, window.decorView)
            ctrl.systemBarsBehavior = WindowInsetsControllerCompat.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE
            if (showChrome) ctrl.show(WindowInsetsCompat.Type.systemBars())
            else ctrl.hide(WindowInsetsCompat.Type.systemBars())
        }
        onDispose {
            val w = (context as? Activity)?.window
            if (w != null) {
                WindowCompat.getInsetsController(w, w.decorView).show(WindowInsetsCompat.Type.systemBars())
            }
        }
    }

    Box(
        modifier = Modifier
            .fillMaxSize()
            .background(Color(0xFF0B0C0E))
    ) {
        when {
            loadingList -> {
                CircularProgressIndicator(
                    modifier = Modifier.align(Alignment.Center),
                    color = MoyuOrange
                )
            }
            errorMsg != null || pages.isEmpty() -> {
                Column(
                    modifier = Modifier.align(Alignment.Center).padding(24.dp),
                    horizontalAlignment = Alignment.CenterHorizontally
                ) {
                    Text(errorMsg ?: "未找到可阅读的图片", color = Color.White)
                    Spacer(Modifier.height(12.dp))
                    Button(onClick = onClose) { Text("返回") }
                }
            }
            direction == ReadDirection.WEBTOON -> {
                val listState = rememberLazyListState(
                    initialFirstVisibleItemIndex = (currentPage - 1).coerceIn(0, pages.lastIndex)
                )
                LaunchedEffect(listState.firstVisibleItemIndex) {
                    val p = listState.firstVisibleItemIndex + 1
                    currentPage = p
                    onProgress(p, pages.size)
                }
                LaunchedEffect(volumeEvents) {
                    volumeEvents.collect { delta ->
                        val next = (listState.firstVisibleItemIndex + delta).coerceIn(0, pages.lastIndex)
                        listState.animateScrollToItem(next)
                    }
                }
                LazyColumn(
                    state = listState,
                    modifier = Modifier
                        .fillMaxSize()
                        .pointerInput(Unit) {
                            detectTapGestures(onTap = { showChrome = !showChrome })
                        }
                ) {
                    itemsIndexed(pages, key = { idx, _ -> idx }) { idx, ref ->
                        ComicPageImage(
                            book = book,
                            index = idx,
                            ref = ref,
                            engine = engine,
                            cache = bitmapCache,
                            zoomable = false,
                            modifier = Modifier.fillMaxWidth()
                        )
                    }
                }
            }
            else -> {
                val pagerState = rememberPagerState(
                    initialPage = (currentPage - 1).coerceIn(0, pages.lastIndex),
                    pageCount = { pages.size }
                )
                LaunchedEffect(pagerState.currentPage) {
                    val p = pagerState.currentPage + 1
                    currentPage = p
                    onProgress(p, pages.size)
                    // Prefetch neighboring pages
                    withContext(Dispatchers.IO) {
                        for (offset in listOf(1, 2, -1)) {
                            val t = pagerState.currentPage + offset
                            if (t in pages.indices && bitmapCache.get(t) == null) {
                                engine.decodeComicPage(book, pages[t])?.let { bitmapCache.put(t, it) }
                            }
                        }
                    }
                }
                LaunchedEffect(volumeEvents, direction) {
                    volumeEvents.collect { delta ->
                        val next = (pagerState.currentPage + delta).coerceIn(0, pages.lastIndex)
                        pagerState.animateScrollToPage(next)
                    }
                }
                val layoutDir = if (direction == ReadDirection.RTL) LayoutDirection.Rtl else LayoutDirection.Ltr
                CompositionLocalProvider(LocalLayoutDirection provides layoutDir) {
                    HorizontalPager(
                        state = pagerState,
                        modifier = Modifier.fillMaxSize()
                    ) { pageIdx ->
                        ComicPageImage(
                            book = book,
                            index = pageIdx,
                            ref = pages[pageIdx],
                            engine = engine,
                            cache = bitmapCache,
                            zoomable = true,
                            onZoneTap = { zone ->
                                when (zone) {
                                    0 -> showChrome = !showChrome
                                    -1 -> scope.launch {
                                        val delta = if (direction == ReadDirection.RTL) 1 else -1
                                        val t = (pagerState.currentPage + delta).coerceIn(0, pages.lastIndex)
                                        pagerState.animateScrollToPage(t)
                                    }
                                    1 -> scope.launch {
                                        val delta = if (direction == ReadDirection.RTL) -1 else 1
                                        val t = (pagerState.currentPage + delta).coerceIn(0, pages.lastIndex)
                                        pagerState.animateScrollToPage(t)
                                    }
                                }
                            },
                            modifier = Modifier.fillMaxSize()
                        )
                    }
                }
            }
        }

        // Brightness & warm eye-care overlay
        if (brightness < 0.99f) {
            Box(
                modifier = Modifier
                    .fillMaxSize()
                    .background(Color.Black.copy(alpha = (1f - brightness).coerceIn(0f, 0.7f)))
            )
        }
        if (warmFilter > 0.01f) {
            Box(
                modifier = Modifier
                    .fillMaxSize()
                    .background(Color(0xFFFFB74D).copy(alpha = (warmFilter * 0.35f).coerceIn(0f, 0.35f)))
            )
        }

        // Top Bar
        AnimatedVisibility(
            visible = showChrome,
            enter = fadeIn(),
            exit = fadeOut(),
            modifier = Modifier.align(Alignment.TopCenter)
        ) {
            Surface(color = Color(0xE6191B1E)) {
                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .padding(horizontal = 4.dp, vertical = 6.dp),
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    IconButton(onClick = onClose) {
                        Icon(Icons.Default.ArrowBack, contentDescription = "返回", tint = Color.White)
                    }
                    Text(
                        book.title,
                        color = Color.White,
                        fontWeight = FontWeight.SemiBold,
                        maxLines = 1,
                        overflow = TextOverflow.Ellipsis,
                        modifier = Modifier.weight(1f)
                    )
                    TextButton(onClick = {
                        val next = when (direction) {
                            ReadDirection.RTL -> ReadDirection.LTR
                            ReadDirection.LTR -> ReadDirection.WEBTOON
                            ReadDirection.WEBTOON -> ReadDirection.RTL
                        }
                        direction = next
                        onDisplayChanged(brightness, warmFilter, next)
                    }) {
                        Text(direction.label, color = MoyuOrange, fontSize = 12.sp)
                    }
                    val isBookmarked = bookmarks.any { it.page == currentPage }
                    IconButton(onClick = { onToggleBookmark(currentPage) }) {
                        Icon(
                            if (isBookmarked) Icons.Filled.Bookmark else Icons.Outlined.BookmarkBorder,
                            contentDescription = "书签",
                            tint = if (isBookmarked) MoyuOrange else Color.White
                        )
                    }
                    IconButton(onClick = { showBookmarks = true }) {
                        Icon(Icons.Default.Bookmarks, contentDescription = "书签列表", tint = Color.White)
                    }
                    IconButton(onClick = { showDisplay = !showDisplay }) {
                        Icon(Icons.Default.Tune, contentDescription = "显示设置", tint = Color.White)
                    }
                }
            }
        }

        // Display Panel
        AnimatedVisibility(
            visible = showChrome && showDisplay,
            modifier = Modifier
                .align(Alignment.TopCenter)
                .padding(top = 58.dp, start = 12.dp, end = 12.dp)
        ) {
            Surface(color = Color(0xF0202328), shape = RoundedCornerShape(14.dp)) {
                Column(modifier = Modifier.padding(14.dp)) {
                    Text("亮度 ${(brightness * 100).toInt()}%", color = Color.White, fontSize = 12.sp)
                    Slider(
                        value = brightness,
                        onValueChange = {
                            brightness = it
                            onDisplayChanged(it, warmFilter, direction)
                        },
                        valueRange = 0.35f..1f
                    )
                    Text("暖色护眼 ${(warmFilter * 100).toInt()}%", color = Color.White, fontSize = 12.sp)
                    Slider(
                        value = warmFilter,
                        onValueChange = {
                            warmFilter = it
                            onDisplayChanged(brightness, it, direction)
                        },
                        valueRange = 0f..1f
                    )
                }
            }
        }

        // Bottom Bar
        if (pages.isNotEmpty()) {
            AnimatedVisibility(
                visible = showChrome,
                enter = fadeIn(),
                exit = fadeOut(),
                modifier = Modifier.align(Alignment.BottomCenter)
            ) {
                Surface(color = Color(0xE6191B1E)) {
                    Row(
                        modifier = Modifier
                            .fillMaxWidth()
                            .padding(horizontal = 12.dp, vertical = 8.dp),
                        verticalAlignment = Alignment.CenterVertically
                    ) {
                        Text(
                            "$currentPage / ${pages.size}",
                            color = Color.White,
                            fontSize = 13.sp,
                            modifier = Modifier
                                .clickable { showJump = true }
                                .padding(horizontal = 8.dp, vertical = 4.dp)
                        )
                        Spacer(Modifier.width(6.dp))
                        Slider(
                            value = currentPage.toFloat(),
                            onValueChange = { currentPage = it.toInt().coerceIn(1, pages.size) },
                            onValueChangeFinished = {
                                onProgress(currentPage, pages.size)
                                if (direction == ReadDirection.WEBTOON) {
                                    // Webtoon will jump on recompose below
                                }
                            },
                            valueRange = 1f..pages.size.coerceAtLeast(1).toFloat(),
                            modifier = Modifier.weight(1f)
                        )
                    }
                }
            }
        }
    }

    if (showJump && pages.isNotEmpty()) {
        var input by remember { mutableStateOf(currentPage.toString()) }
        AlertDialog(
            onDismissRequest = { showJump = false },
            title = { Text("跳转页码") },
            text = {
                OutlinedTextField(
                    value = input,
                    onValueChange = { input = it.filter(Char::isDigit) },
                    label = { Text("1 - ${pages.size}") },
                    singleLine = true
                )
            },
            confirmButton = {
                TextButton(onClick = {
                    val target = input.toIntOrNull()?.coerceIn(1, pages.size)
                    if (target != null) {
                        currentPage = target
                        onProgress(target, pages.size)
                    }
                    showJump = false
                }) { Text("跳转") }
            },
            dismissButton = {
                TextButton(onClick = { showJump = false }) { Text("取消") }
            }
        )
    }

    if (showBookmarks) {
        AlertDialog(
            onDismissRequest = { showBookmarks = false },
            title = { Text("页内书签") },
            text = {
                if (bookmarks.isEmpty()) {
                    Text("暂无书签，点击顶部书签图标即可添加。")
                } else {
                    Column(verticalArrangement = Arrangement.spacedBy(6.dp)) {
                        bookmarks.forEach { bm ->
                            TextButton(
                                onClick = {
                                    currentPage = bm.page.coerceIn(1, pages.size.coerceAtLeast(1))
                                    onProgress(currentPage, pages.size.coerceAtLeast(1))
                                    showBookmarks = false
                                },
                                modifier = Modifier.fillMaxWidth()
                            ) {
                                Text("第 ${bm.page} 页${if (bm.note.isNotEmpty()) " · ${bm.note}" else ""}")
                            }
                        }
                    }
                }
            },
            confirmButton = {
                TextButton(onClick = { showBookmarks = false }) { Text("关闭") }
            }
        )
    }
}

@Composable
private fun ComicPageImage(
    book: LocalBook,
    index: Int,
    ref: ComicPageRef,
    engine: ArchiveAndDocEngine,
    cache: LruCache<Int, Bitmap>,
    zoomable: Boolean,
    onZoneTap: ((Int) -> Unit)? = null,
    modifier: Modifier = Modifier
) {
    var bmp by remember(book.id, index) { mutableStateOf(cache.get(index)) }
    var scale by remember(book.id, index) { mutableFloatStateOf(1f) }
    var offset by remember(book.id, index) { mutableStateOf(Offset.Zero) }

    LaunchedEffect(book.id, index) {
        if (bmp == null) {
            val decoded = withContext(Dispatchers.IO) { engine.decodeComicPage(book, ref) }
            if (decoded != null) {
                cache.put(index, decoded)
                bmp = decoded
            }
        }
    }

    val gestureMod = if (zoomable) {
        modifier
            .pointerInput(book.id, index) {
                detectTapGestures(
                    onDoubleTap = {
                        if (scale > 1.05f) {
                            scale = 1f
                            offset = Offset.Zero
                        } else {
                            scale = 2.2f
                        }
                    },
                    onTap = { pos ->
                        val ratio = pos.x / size.width.coerceAtLeast(1)
                        val zone = when {
                            ratio < 0.33f -> -1
                            ratio > 0.67f -> 1
                            else -> 0
                        }
                        onZoneTap?.invoke(zone)
                    }
                )
            }
            .pointerInput(book.id, index) {
                detectTransformGestures { _, pan, zoom, _ ->
                    val newScale = (scale * zoom).coerceIn(1f, 4f)
                    scale = newScale
                    offset = if (newScale > 1.01f) {
                        Offset(offset.x + pan.x, offset.y + pan.y)
                    } else {
                        Offset.Zero
                    }
                }
            }
            .graphicsLayer {
                scaleX = scale
                scaleY = scale
                translationX = offset.x
                translationY = offset.y
            }
    } else {
        modifier
    }

    Box(modifier = gestureMod, contentAlignment = Alignment.Center) {
        val loaded = bmp
        if (loaded != null) {
            Image(
                bitmap = loaded.asImageBitmap(),
                contentDescription = ref.name,
                modifier = if (zoomable) Modifier.fillMaxSize() else Modifier.fillMaxWidth(),
                contentScale = if (zoomable) ContentScale.Fit else ContentScale.FillWidth
            )
        } else {
            Box(
                modifier = Modifier
                    .fillMaxWidth()
                    .height(220.dp),
                contentAlignment = Alignment.Center
            ) {
                CircularProgressIndicator(modifier = Modifier.size(28.dp), color = MoyuOrange, strokeWidth = 2.dp)
            }
        }
    }
}
