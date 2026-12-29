package com.moyu.reader.ui

import android.graphics.Bitmap
import androidx.compose.animation.AnimatedVisibility
import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.gestures.detectTapGestures
import androidx.compose.foundation.gestures.detectTransformGestures
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.ArrowBack
import androidx.compose.material.icons.filled.ChevronLeft
import androidx.compose.material.icons.filled.ChevronRight
import androidx.compose.material.icons.filled.DarkMode
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Slider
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
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.ColorFilter
import androidx.compose.ui.graphics.ColorMatrix
import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.moyu.reader.data.ArchiveAndDocEngine
import com.moyu.reader.model.LocalBook
import com.moyu.reader.ui.theme.MoyuOrange
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext

@Composable
fun PdfReaderScreen(
    book: LocalBook,
    initialPage: Int,
    engine: ArchiveAndDocEngine,
    onProgress: (Int, Int) -> Unit,
    onClose: () -> Unit
) {
    var totalPages by remember(book.id) { mutableIntStateOf(book.pageCount.coerceAtLeast(0)) }
    var currentPage by remember(book.id) { mutableIntStateOf(initialPage.coerceAtLeast(1)) }
    var bmp by remember(book.id, currentPage) { mutableStateOf<Bitmap?>(null) }
    var loading by remember(book.id) { mutableStateOf(true) }
    var showChrome by remember { mutableStateOf(true) }
    var invertDark by remember { mutableStateOf(false) }
    var showJump by remember { mutableStateOf(false) }
    var scale by remember(currentPage) { mutableFloatStateOf(1f) }
    var offset by remember(currentPage) { mutableStateOf(Offset.Zero) }

    LaunchedEffect(book.id) {
        if (totalPages <= 0) {
            totalPages = withContext(Dispatchers.IO) { engine.getPdfPageCount(book) }
        }
        if (totalPages > 0) currentPage = currentPage.coerceIn(1, totalPages)
        loading = false
    }

    LaunchedEffect(book.id, currentPage, totalPages) {
        if (totalPages > 0) {
            onProgress(currentPage, totalPages)
            bmp = withContext(Dispatchers.IO) { engine.renderPdfPage(book, currentPage - 1) }
        }
    }

    val invertFilter = remember(invertDark) {
        if (!invertDark) null
        else ColorFilter.colorMatrix(
            ColorMatrix(
                floatArrayOf(
                    -1f, 0f, 0f, 0f, 255f,
                    0f, -1f, 0f, 0f, 255f,
                    0f, 0f, -1f, 0f, 255f,
                    0f, 0f, 0f, 1f, 0f
                )
            )
        )
    }

    Box(
        modifier = Modifier
            .fillMaxSize()
            .background(if (invertDark) Color(0xFF121212) else Color(0xFF2B2D30))
    ) {
        if (loading) {
            CircularProgressIndicator(modifier = Modifier.align(Alignment.Center), color = MoyuOrange)
        } else if (totalPages <= 0) {
            Column(modifier = Modifier.align(Alignment.Center), horizontalAlignment = Alignment.CenterHorizontally) {
                Text("无法打开 PDF 文件", color = Color.White)
                TextButton(onClick = onClose) { Text("返回") }
            }
        } else {
            val loaded = bmp
            Box(
                modifier = Modifier
                    .fillMaxSize()
                    .pointerInput(currentPage, totalPages) {
                        detectTapGestures(
                            onDoubleTap = {
                                if (scale > 1.05f) {
                                    scale = 1f
                                    offset = Offset.Zero
                                } else {
                                    scale = 2.0f
                                }
                            },
                            onTap = { pos ->
                                val r = pos.x / size.width.coerceAtLeast(1)
                                when {
                                    r < 0.25f && currentPage > 1 -> currentPage--
                                    r > 0.75f && currentPage < totalPages -> currentPage++
                                    else -> showChrome = !showChrome
                                }
                            }
                        )
                    }
                    .pointerInput(currentPage) {
                        detectTransformGestures { _, pan, zoom, _ ->
                            val s = (scale * zoom).coerceIn(1f, 4f)
                            scale = s
                            offset = if (s > 1.01f) Offset(offset.x + pan.x, offset.y + pan.y) else Offset.Zero
                        }
                    }
                    .graphicsLayer {
                        scaleX = scale
                        scaleY = scale
                        translationX = offset.x
                        translationY = offset.y
                    },
                contentAlignment = Alignment.Center
            ) {
                if (loaded != null) {
                    Image(
                        bitmap = loaded.asImageBitmap(),
                        contentDescription = "PDF 第 $currentPage 页",
                        modifier = Modifier.fillMaxSize(),
                        contentScale = ContentScale.Fit,
                        colorFilter = invertFilter
                    )
                } else {
                    CircularProgressIndicator(color = MoyuOrange)
                }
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
                    IconButton(onClick = { invertDark = !invertDark }) {
                        Icon(
                            Icons.Default.DarkMode,
                            contentDescription = "反色护眼",
                            tint = if (invertDark) MoyuOrange else Color.White
                        )
                    }
                }
            }
        }

        if (totalPages > 0) {
            AnimatedVisibility(visible = showChrome, modifier = Modifier.align(Alignment.BottomCenter)) {
                Surface(color = Color(0xE6191B1E)) {
                    Row(
                        modifier = Modifier.fillMaxWidth().padding(horizontal = 6.dp, vertical = 6.dp),
                        verticalAlignment = Alignment.CenterVertically
                    ) {
                        IconButton(onClick = { if (currentPage > 1) currentPage-- }, enabled = currentPage > 1) {
                            Icon(Icons.Default.ChevronLeft, contentDescription = "上一页", tint = Color.White)
                        }
                        Text(
                            "$currentPage / $totalPages",
                            color = Color.White,
                            fontSize = 13.sp,
                            modifier = Modifier.clickable { showJump = true }.padding(horizontal = 6.dp)
                        )
                        Spacer(Modifier.width(4.dp))
                        Slider(
                            value = currentPage.toFloat(),
                            onValueChange = { currentPage = it.toInt().coerceIn(1, totalPages) },
                            valueRange = 1f..totalPages.coerceAtLeast(1).toFloat(),
                            modifier = Modifier.weight(1f)
                        )
                        IconButton(onClick = { if (currentPage < totalPages) currentPage++ }, enabled = currentPage < totalPages) {
                            Icon(Icons.Default.ChevronRight, contentDescription = "下一页", tint = Color.White)
                        }
                    }
                }
            }
        }
    }

    if (showJump && totalPages > 0) {
        var input by remember { mutableStateOf(currentPage.toString()) }
        AlertDialog(
            onDismissRequest = { showJump = false },
            title = { Text("跳转页码") },
            text = {
                OutlinedTextField(
                    value = input,
                    onValueChange = { input = it.filter(Char::isDigit) },
                    label = { Text("1 - $totalPages") },
                    singleLine = true
                )
            },
            confirmButton = {
                TextButton(onClick = {
                    input.toIntOrNull()?.let { currentPage = it.coerceIn(1, totalPages) }
                    showJump = false
                }) { Text("跳转") }
            },
            dismissButton = {
                TextButton(onClick = { showJump = false }) { Text("取消") }
            }
        )
    }
}
