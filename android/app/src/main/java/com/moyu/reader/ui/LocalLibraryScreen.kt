package com.moyu.reader.ui

import android.graphics.Bitmap
import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.aspectRatio
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyRow
import androidx.compose.foundation.lazy.grid.GridCells
import androidx.compose.foundation.lazy.grid.GridItemSpan
import androidx.compose.foundation.lazy.grid.LazyVerticalGrid
import androidx.compose.foundation.lazy.grid.items
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Close
import androidx.compose.material.icons.filled.CreateNewFolder
import androidx.compose.material.icons.filled.Description
import androidx.compose.material.icons.filled.FolderOpen
import androidx.compose.material.icons.filled.Refresh
import androidx.compose.material.icons.filled.Search
import androidx.compose.material.icons.filled.Star
import androidx.compose.material.icons.outlined.StarBorder
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.FilterChip
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TopAppBar
import androidx.compose.material3.TopAppBarDefaults
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.moyu.reader.data.ArchiveAndDocEngine
import com.moyu.reader.data.NaturalSort
import com.moyu.reader.model.ItemType
import com.moyu.reader.model.LocalBook
import com.moyu.reader.model.LocalFolder
import com.moyu.reader.model.ReadingProgress
import com.moyu.reader.ui.theme.MoyuOrange
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext

private enum class LibraryFilter(val label: String) {
    ALL("全部"),
    COMIC("漫画"),
    PDF("PDF"),
    EPUB("EPUB"),
    TEXT("文本"),
    OFFLINE("离线缓存"),
    FAV("★ 收藏")
}

private enum class LibrarySort(val label: String) {
    NAME("按名称"),
    RECENT("最近阅读")
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun LocalLibraryScreen(
    folders: List<LocalFolder>,
    books: List<LocalBook>,
    progressMap: Map<String, ReadingProgress>,
    favorites: Set<String>,
    isScanning: Boolean,
    engine: ArchiveAndDocEngine,
    onAddFolder: () -> Unit,
    onOpenSingleFile: () -> Unit,
    onRemoveFolder: (String) -> Unit,
    onRefresh: () -> Unit,
    onOpenBook: (LocalBook) -> Unit,
    onToggleFavorite: (String) -> Unit
) {
    var query by remember { mutableStateOf("") }
    var filter by remember { mutableStateOf(LibraryFilter.ALL) }
    var sort by remember { mutableStateOf(LibrarySort.NAME) }

    val filteredBooks = remember(books, query, filter, sort, progressMap, favorites) {
        val q = query.trim().lowercase()
        books.filter { b ->
            val matchFilter = when (filter) {
                LibraryFilter.ALL -> true
                LibraryFilter.COMIC -> b.type.isComic
                LibraryFilter.PDF -> b.type == ItemType.PDF
                LibraryFilter.EPUB -> b.type == ItemType.EPUB
                LibraryFilter.TEXT -> b.type == ItemType.TEXT
                LibraryFilter.OFFLINE -> b.isOfflineCache
                LibraryFilter.FAV -> favorites.contains(b.id)
            }
            val matchQuery = q.isEmpty() ||
                b.title.lowercase().contains(q) ||
                b.author.lowercase().contains(q) ||
                b.displayName.lowercase().contains(q) ||
                b.tags.any { it.lowercase().contains(q) }
            matchFilter && matchQuery
        }.sortedWith { a, b ->
            when (sort) {
                LibrarySort.NAME -> NaturalSort.compare(a.title, b.title)
                LibrarySort.RECENT -> {
                    val ta = progressMap[a.id]?.updatedAt ?: 0L
                    val tb = progressMap[b.id]?.updatedAt ?: 0L
                    if (ta != tb) tb.compareTo(ta) else NaturalSort.compare(a.title, b.title)
                }
            }
        }
    }

    val continueBooks = remember(books, progressMap) {
        books.mapNotNull { b -> progressMap[b.id]?.let { b to it } }
            .sortedByDescending { it.second.updatedAt }
            .take(10)
    }

    Scaffold(
        topBar = {
            TopAppBar(
                title = {
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        Box(
                            modifier = Modifier
                                .size(28.dp)
                                .clip(RoundedCornerShape(8.dp))
                                .background(MoyuOrange),
                            contentAlignment = Alignment.Center
                        ) {
                            Text("墨", color = Color.White, fontWeight = FontWeight.Bold, fontSize = 15.sp)
                        }
                        Spacer(Modifier.width(8.dp))
                        Text("本地书房", fontWeight = FontWeight.Bold)
                    }
                },
                actions = {
                    IconButton(onClick = onOpenSingleFile) {
                        Icon(Icons.Default.Description, contentDescription = "打开单文件")
                    }
                    IconButton(onClick = onAddFolder) {
                        Icon(Icons.Default.CreateNewFolder, contentDescription = "添加本地目录")
                    }
                    IconButton(onClick = onRefresh, enabled = !isScanning && folders.isNotEmpty()) {
                        if (isScanning) {
                            CircularProgressIndicator(modifier = Modifier.size(18.dp), strokeWidth = 2.dp)
                        } else {
                            Icon(Icons.Default.Refresh, contentDescription = "刷新扫描")
                        }
                    }
                },
                colors = TopAppBarDefaults.topAppBarColors(
                    containerColor = MaterialTheme.colorScheme.surface
                )
            )
        }
    ) { padding ->
        if (folders.isEmpty() && books.isEmpty()) {
            EmptyLocalLibrary(
                modifier = Modifier
                    .fillMaxSize()
                    .padding(padding),
                onAddFolder = onAddFolder,
                onOpenSingleFile = onOpenSingleFile
            )
            return@Scaffold
        }

        LazyVerticalGrid(
            columns = GridCells.Fixed(2),
            modifier = Modifier
                .fillMaxSize()
                .padding(padding),
            contentPadding = PaddingValues(12.dp),
            horizontalArrangement = Arrangement.spacedBy(12.dp),
            verticalArrangement = Arrangement.spacedBy(12.dp)
        ) {
            if (folders.isNotEmpty()) {
                item(span = { GridItemSpan(2) }) {
                    LazyRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        items(folders, key = { it.treeUri }) { folder ->
                            Surface(
                                shape = RoundedCornerShape(999.dp),
                                color = MaterialTheme.colorScheme.surfaceVariant
                            ) {
                                Row(
                                    verticalAlignment = Alignment.CenterVertically,
                                    modifier = Modifier.padding(start = 12.dp, end = 4.dp, top = 4.dp, bottom = 4.dp)
                                ) {
                                    Icon(
                                        Icons.Default.FolderOpen,
                                        contentDescription = null,
                                        modifier = Modifier.size(15.dp),
                                        tint = MaterialTheme.colorScheme.primary
                                    )
                                    Spacer(Modifier.width(4.dp))
                                    Text(
                                        folder.displayName,
                                        style = MaterialTheme.typography.labelMedium,
                                        maxLines = 1,
                                        overflow = TextOverflow.Ellipsis
                                    )
                                    IconButton(
                                        onClick = { onRemoveFolder(folder.treeUri) },
                                        modifier = Modifier.size(24.dp)
                                    ) {
                                        Icon(
                                            Icons.Default.Close,
                                            contentDescription = "移除目录",
                                            modifier = Modifier.size(14.dp)
                                        )
                                    }
                                }
                            }
                        }
                    }
                }
            }

            if (continueBooks.isNotEmpty()) {
                item(span = { GridItemSpan(2) }) {
                    Column {
                        Text(
                            "继续阅读",
                            style = MaterialTheme.typography.titleSmall,
                            color = MaterialTheme.colorScheme.onSurfaceVariant,
                            modifier = Modifier.padding(bottom = 8.dp)
                        )
                        LazyRow(horizontalArrangement = Arrangement.spacedBy(10.dp)) {
                            items(continueBooks, key = { it.first.id }) { (book, prog) ->
                                ContinueCard(
                                    book = book,
                                    progress = prog,
                                    engine = engine,
                                    onClick = { onOpenBook(book) }
                                )
                            }
                        }
                    }
                }
            }

            item(span = { GridItemSpan(2) }) {
                OutlinedTextField(
                    value = query,
                    onValueChange = { query = it },
                    modifier = Modifier.fillMaxWidth(),
                    singleLine = true,
                    placeholder = { Text("搜索标题、作者或标签") },
                    leadingIcon = { Icon(Icons.Default.Search, contentDescription = null) },
                    trailingIcon = {
                        if (query.isNotEmpty()) {
                            IconButton(onClick = { query = "" }) {
                                Icon(Icons.Default.Close, contentDescription = "清空")
                            }
                        }
                    },
                    shape = RoundedCornerShape(12.dp)
                )
            }

            item(span = { GridItemSpan(2) }) {
                LazyRow(
                    horizontalArrangement = Arrangement.spacedBy(8.dp),
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    items(LibraryFilter.values()) { f ->
                        FilterChip(
                            selected = filter == f,
                            onClick = { filter = f },
                            label = { Text(f.label) }
                        )
                    }
                    item {
                        FilterChip(
                            selected = sort == LibrarySort.RECENT,
                            onClick = {
                                sort = if (sort == LibrarySort.NAME) LibrarySort.RECENT else LibrarySort.NAME
                            },
                            label = { Text(sort.label) }
                        )
                    }
                }
            }

            if (filteredBooks.isEmpty()) {
                item(span = { GridItemSpan(2) }) {
                    Box(
                        modifier = Modifier
                            .fillMaxWidth()
                            .padding(vertical = 48.dp),
                        contentAlignment = Alignment.Center
                    ) {
                        Text(
                            if (isScanning) "正在扫描手机本地文件…" else "没有找到匹配的作品",
                            color = MaterialTheme.colorScheme.onSurfaceVariant
                        )
                    }
                }
            } else {
                items(filteredBooks, key = { it.id }) { book ->
                    BookCard(
                        book = book,
                        progress = progressMap[book.id],
                        isFavorite = favorites.contains(book.id),
                        engine = engine,
                        onClick = { onOpenBook(book) },
                        onToggleFavorite = { onToggleFavorite(book.id) }
                    )
                }
            }
        }
    }
}

@Composable
private fun EmptyLocalLibrary(
    modifier: Modifier,
    onAddFolder: () -> Unit,
    onOpenSingleFile: () -> Unit
) {
    Column(
        modifier = modifier.padding(horizontal = 28.dp),
        horizontalAlignment = Alignment.CenterHorizontally,
        verticalArrangement = Arrangement.Center
    ) {
        Box(
            modifier = Modifier
                .size(72.dp)
                .clip(RoundedCornerShape(20.dp))
                .background(MoyuOrange),
            contentAlignment = Alignment.Center
        ) {
            Text("墨", color = Color.White, fontSize = 36.sp, fontWeight = FontWeight.Bold)
        }
        Spacer(Modifier.height(18.dp))
        Text("墨屿手机阅读器", style = MaterialTheme.typography.headlineSmall, fontWeight = FontWeight.Bold)
        Spacer(Modifier.height(8.dp))
        Text(
            "直接阅读手机本地的漫画文件夹、CBZ / ZIP 压缩包、PDF、EPUB 与 TXT / Markdown 文档，无需联网。",
            style = MaterialTheme.typography.bodyMedium,
            color = MaterialTheme.colorScheme.onSurfaceVariant
        )
        Spacer(Modifier.height(24.dp))
        Button(onClick = onAddFolder, modifier = Modifier.fillMaxWidth()) {
            Icon(Icons.Default.CreateNewFolder, contentDescription = null)
            Spacer(Modifier.width(8.dp))
            Text("添加手机本地目录")
        }
        Spacer(Modifier.height(10.dp))
        OutlinedButton(onClick = onOpenSingleFile, modifier = Modifier.fillMaxWidth()) {
            Icon(Icons.Default.Description, contentDescription = null)
            Spacer(Modifier.width(8.dp))
            Text("直接打开单个文件")
        }
    }
}

@Composable
private fun BookCoverBox(
    book: LocalBook,
    engine: ArchiveAndDocEngine,
    modifier: Modifier = Modifier
) {
    var bmp by remember(book.id) { mutableStateOf<Bitmap?>(null) }
    LaunchedEffect(book.id) {
        if (book.type.isComic || book.type == ItemType.PDF) {
            bmp = withContext(Dispatchers.IO) { engine.getCoverBitmap(book) }
        }
    }
    Box(
        modifier = modifier
            .background(MaterialTheme.colorScheme.surfaceVariant),
        contentAlignment = Alignment.Center
    ) {
        val loaded = bmp
        if (loaded != null) {
            Image(
                bitmap = loaded.asImageBitmap(),
                contentDescription = book.title,
                modifier = Modifier.fillMaxSize(),
                contentScale = ContentScale.Crop
            )
        } else {
            val badgeColor = when (book.type) {
                ItemType.PDF -> Color(0xFFB64020)
                ItemType.EPUB -> Color(0xFF2C7A56)
                ItemType.TEXT -> Color(0xFF5D625E)
                else -> MaterialTheme.colorScheme.primary
            }
            Column(horizontalAlignment = Alignment.CenterHorizontally) {
                Text(
                    book.type.label,
                    color = badgeColor,
                    fontWeight = FontWeight.Bold,
                    fontSize = 18.sp
                )
                Spacer(Modifier.height(4.dp))
                Text(
                    book.title.take(12),
                    style = MaterialTheme.typography.labelSmall,
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                    maxLines = 2,
                    overflow = TextOverflow.Ellipsis,
                    modifier = Modifier.padding(horizontal = 8.dp)
                )
            }
        }
    }
}

@Composable
private fun ContinueCard(
    book: LocalBook,
    progress: ReadingProgress,
    engine: ArchiveAndDocEngine,
    onClick: () -> Unit
) {
    Column(
        modifier = Modifier
            .width(104.dp)
            .clickable(onClick = onClick)
    ) {
        Box(
            modifier = Modifier
                .fillMaxWidth()
                .aspectRatio(0.7f)
                .clip(RoundedCornerShape(10.dp))
        ) {
            BookCoverBox(book = book, engine = engine, modifier = Modifier.fillMaxSize())
            val ratio = (progress.page.toFloat() / progress.total.coerceAtLeast(1)).coerceIn(0f, 1f)
            LinearProgressIndicator(
                progress = ratio,
                modifier = Modifier
                    .fillMaxWidth()
                    .height(4.dp)
                    .align(Alignment.BottomCenter),
                color = MoyuOrange,
                trackColor = Color.Black.copy(alpha = 0.35f)
            )
        }
        Spacer(Modifier.height(4.dp))
        Text(book.title, style = MaterialTheme.typography.labelMedium, maxLines = 1, overflow = TextOverflow.Ellipsis)
        Text(
            "${progress.page}/${progress.total}",
            style = MaterialTheme.typography.labelSmall,
            color = MaterialTheme.colorScheme.primary
        )
    }
}

@Composable
private fun BookCard(
    book: LocalBook,
    progress: ReadingProgress?,
    isFavorite: Boolean,
    engine: ArchiveAndDocEngine,
    onClick: () -> Unit,
    onToggleFavorite: () -> Unit
) {
    Card(
        modifier = Modifier
            .fillMaxWidth()
            .clickable(onClick = onClick),
        shape = RoundedCornerShape(14.dp),
        colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surface),
        elevation = CardDefaults.cardElevation(defaultElevation = 1.dp)
    ) {
        Column {
            Box(
                modifier = Modifier
                    .fillMaxWidth()
                    .aspectRatio(0.71f)
            ) {
                BookCoverBox(book = book, engine = engine, modifier = Modifier.fillMaxSize())
                Surface(
                    shape = RoundedCornerShape(6.dp),
                    color = if (book.isOfflineCache) Color(0xCC2C7A56) else Color.Black.copy(alpha = 0.65f),
                    modifier = Modifier
                        .align(Alignment.TopStart)
                        .padding(6.dp)
                ) {
                    Text(
                        if (book.isOfflineCache) "离线·${book.type.label}" else book.type.label,
                        color = Color.White,
                        fontSize = 10.sp,
                        modifier = Modifier.padding(horizontal = 6.dp, vertical = 2.dp)
                    )
                }
                IconButton(
                    onClick = onToggleFavorite,
                    modifier = Modifier
                        .align(Alignment.TopEnd)
                        .padding(2.dp)
                        .size(32.dp)
                ) {
                    Icon(
                        imageVector = if (isFavorite) Icons.Filled.Star else Icons.Outlined.StarBorder,
                        contentDescription = "收藏",
                        tint = if (isFavorite) Color(0xFFFBBF24) else Color.White
                    )
                }
                if (book.pageCount > 0) {
                    Surface(
                        shape = RoundedCornerShape(6.dp),
                        color = Color.Black.copy(alpha = 0.65f),
                        modifier = Modifier
                            .align(Alignment.BottomEnd)
                            .padding(6.dp)
                    ) {
                        val txt = if (progress != null) "${progress.page}/${book.pageCount}" else "${book.pageCount}P"
                        Text(
                            txt,
                            color = Color.White,
                            fontSize = 10.sp,
                            modifier = Modifier.padding(horizontal = 6.dp, vertical = 2.dp)
                        )
                    }
                }
            }
            Column(modifier = Modifier.padding(horizontal = 10.dp, vertical = 8.dp)) {
                Text(
                    book.title,
                    style = MaterialTheme.typography.titleSmall,
                    fontWeight = FontWeight.SemiBold,
                    maxLines = 2,
                    overflow = TextOverflow.Ellipsis
                )
                if (book.author.isNotEmpty()) {
                    Text(
                        book.author,
                        style = MaterialTheme.typography.labelSmall,
                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                        maxLines = 1,
                        overflow = TextOverflow.Ellipsis
                    )
                }
            }
        }
    }
}
