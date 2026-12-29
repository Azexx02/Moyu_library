package com.moyu.reader.ui

import androidx.compose.animation.AnimatedVisibility
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.itemsIndexed
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.ArrowBack
import androidx.compose.material.icons.filled.ChevronLeft
import androidx.compose.material.icons.filled.ChevronRight
import androidx.compose.material.icons.filled.FormatListBulleted
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableFloatStateOf
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.AnnotatedString
import androidx.compose.ui.text.SpanStyle
import androidx.compose.ui.text.buildAnnotatedString
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.moyu.reader.data.ArchiveAndDocEngine
import com.moyu.reader.model.EpubChapter
import com.moyu.reader.model.ItemType
import com.moyu.reader.model.LocalBook
import com.moyu.reader.ui.theme.MoyuOrange
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext

@Composable
fun TextReaderScreen(
    book: LocalBook,
    initialChapter: Int,
    initialFontSize: Float,
    initialTheme: Int,
    engine: ArchiveAndDocEngine,
    onProgress: (Int, Int) -> Unit,
    onStyleChanged: (Float, Int) -> Unit,
    onClose: () -> Unit
) {
    var loading by remember(book.id) { mutableStateOf(true) }
    var plainText by remember(book.id) { mutableStateOf("") }
    var chapters by remember(book.id) { mutableStateOf<List<EpubChapter>>(emptyList()) }
    var chapterIndex by remember(book.id) { mutableIntStateOf((initialChapter - 1).coerceAtLeast(0)) }
    var fontSize by remember { mutableFloatStateOf(initialFontSize.coerceIn(13f, 34f)) }
    var themeIdx by remember { mutableIntStateOf(initialTheme.coerceIn(0, 2)) }
    var showChrome by remember { mutableStateOf(true) }
    var showChapters by remember { mutableStateOf(false) }

    val scrollState = rememberScrollState()

    val bgColor = when (themeIdx) {
        1 -> Color(0xFFF3E7C9) // Warm paper
        2 -> Color(0xFF1A1D1E) // Night
        else -> Color(0xFFFFFEFA) // Crisp white paper
    }
    val fgColor = when (themeIdx) {
        1 -> Color(0xFF3E3222)
        2 -> Color(0xFFDAD5C8)
        else -> Color(0xFF212625)
    }

    LaunchedEffect(book.id) {
        withContext(Dispatchers.IO) {
            if (book.type == ItemType.EPUB) {
                val (_, ch) = engine.loadEpub(book)
                chapters = ch
                if (ch.isNotEmpty()) chapterIndex = chapterIndex.coerceIn(0, ch.lastIndex)
            } else {
                plainText = engine.loadText(book)
            }
        }
        loading = false
    }

    LaunchedEffect(chapterIndex, chapters.size) {
        if (book.type == ItemType.EPUB && chapters.isNotEmpty()) {
            onProgress(chapterIndex + 1, chapters.size)
            scrollState.scrollTo(0)
        } else if (book.type == ItemType.TEXT) {
            onProgress(1, 1)
        }
    }

    val isMarkdown = book.displayName.lowercase().endsWith(".md")
    val displayText = if (book.type == ItemType.EPUB) {
        chapters.getOrNull(chapterIndex)?.text ?: ""
    } else {
        plainText
    }
    val annotated = remember(displayText, isMarkdown, fgColor) {
        if (isMarkdown) formatSimpleMarkdown(displayText, fgColor)
        else AnnotatedString(displayText)
    }

    Box(modifier = Modifier.fillMaxSize().background(bgColor)) {
        if (loading) {
            CircularProgressIndicator(modifier = Modifier.align(Alignment.Center), color = MoyuOrange)
        } else {
            Column(
                modifier = Modifier
                    .fillMaxSize()
                    .verticalScroll(scrollState)
                    .clickable { showChrome = !showChrome }
                    .padding(horizontal = 20.dp, vertical = 68.dp)
            ) {
                if (book.type == ItemType.EPUB && chapters.isNotEmpty()) {
                    Text(
                        chapters[chapterIndex].title,
                        color = fgColor,
                        fontWeight = FontWeight.Bold,
                        fontSize = (fontSize + 4).sp
                    )
                    Spacer(Modifier.height(14.dp))
                }
                Text(
                    text = annotated,
                    color = fgColor,
                    fontSize = fontSize.sp,
                    lineHeight = (fontSize * 1.65f).sp
                )
            }
        }

        AnimatedVisibility(visible = showChrome, modifier = Modifier.align(Alignment.TopCenter)) {
            Surface(color = Color(0xE6191B1E)) {
                Row(
                    modifier = Modifier.fillMaxWidth().padding(horizontal = 4.dp, vertical = 6.dp),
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
                    if (book.type == ItemType.EPUB && chapters.isNotEmpty()) {
                        IconButton(onClick = { showChapters = true }) {
                            Icon(Icons.Default.FormatListBulleted, contentDescription = "章节目录", tint = Color.White)
                        }
                    }
                    TextButton(onClick = {
                        fontSize = (fontSize - 2f).coerceAtLeast(13f)
                        onStyleChanged(fontSize, themeIdx)
                    }) { Text("A-", color = Color.White) }
                    TextButton(onClick = {
                        fontSize = (fontSize + 2f).coerceAtMost(34f)
                        onStyleChanged(fontSize, themeIdx)
                    }) { Text("A+", color = Color.White) }
                    TextButton(onClick = {
                        themeIdx = (themeIdx + 1) % 3
                        onStyleChanged(fontSize, themeIdx)
                    }) {
                        Text(
                            when (themeIdx) { 1 -> "护眼"; 2 -> "夜间"; else -> "纸白" },
                            color = MoyuOrange
                        )
                    }
                }
            }
        }

        if (book.type == ItemType.EPUB && chapters.isNotEmpty()) {
            AnimatedVisibility(visible = showChrome, modifier = Modifier.align(Alignment.BottomCenter)) {
                Surface(color = Color(0xE6191B1E)) {
                    Row(
                        modifier = Modifier.fillMaxWidth().padding(horizontal = 12.dp, vertical = 6.dp),
                        horizontalArrangement = Arrangement.SpaceBetween,
                        verticalAlignment = Alignment.CenterVertically
                    ) {
                        IconButton(onClick = { if (chapterIndex > 0) chapterIndex-- }, enabled = chapterIndex > 0) {
                            Icon(Icons.Default.ChevronLeft, contentDescription = "上一章", tint = Color.White)
                        }
                        Text("${chapterIndex + 1} / ${chapters.size}", color = Color.White, fontSize = 13.sp)
                        IconButton(
                            onClick = { if (chapterIndex < chapters.lastIndex) chapterIndex++ },
                            enabled = chapterIndex < chapters.lastIndex
                        ) {
                            Icon(Icons.Default.ChevronRight, contentDescription = "下一章", tint = Color.White)
                        }
                    }
                }
            }
        }
    }

    if (showChapters) {
        AlertDialog(
            onDismissRequest = { showChapters = false },
            title = { Text("章节目录") },
            text = {
                LazyColumn(modifier = Modifier.height(340.dp)) {
                    itemsIndexed(chapters) { idx, ch ->
                        TextButton(
                            onClick = {
                                chapterIndex = idx
                                showChapters = false
                            },
                            modifier = Modifier.fillMaxWidth()
                        ) {
                            Text(
                                ch.title,
                                color = if (idx == chapterIndex) MoyuOrange else Color.Unspecified,
                                maxLines = 1,
                                overflow = TextOverflow.Ellipsis
                            )
                        }
                    }
                }
            },
            confirmButton = {
                TextButton(onClick = { showChapters = false }) { Text("关闭") }
            }
        )
    }
}

private fun formatSimpleMarkdown(text: String, baseColor: Color): AnnotatedString {
    return buildAnnotatedString {
        var inCode = false
        val lines = text.lines()
        lines.forEachIndexed { idx, line ->
            if (line.trimStart().startsWith("```")) {
                inCode = !inCode
            } else if (inCode) {
                pushStyle(SpanStyle(fontFamily = FontFamily.Monospace, color = baseColor.copy(alpha = 0.88f)))
                append(line)
                pop()
            } else if (line.startsWith("#")) {
                val hashes = line.takeWhile { it == '#' }.length.coerceAtMost(4)
                val clean = line.drop(hashes).trimStart()
                pushStyle(SpanStyle(fontWeight = FontWeight.Bold, fontSize = (24 - hashes * 2).sp))
                append(clean)
                pop()
            } else if (line.startsWith(">")) {
                pushStyle(SpanStyle(color = baseColor.copy(alpha = 0.72f)))
                append("▎ " + line.drop(1).trimStart())
                pop()
            } else {
                append(line)
            }
            if (idx != lines.lastIndex) append('\n')
        }
    }
}
