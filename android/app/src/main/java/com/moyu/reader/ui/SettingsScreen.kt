package com.moyu.reader.ui

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.FilterChip
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.TopAppBar
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableLongStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import com.moyu.reader.model.AppSettings
import com.moyu.reader.model.ReadDirection
import com.moyu.reader.model.ThemeMode

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun SettingsScreen(
    settings: AppSettings,
    cacheBytes: Long,
    offlineBytes: Long,
    offlineCount: Int,
    onUpdateSettings: (AppSettings) -> Unit,
    onClearCache: () -> Long,
    onClearOfflineCache: () -> Long
) {
    var shownCacheBytes by remember(cacheBytes) { mutableLongStateOf(cacheBytes) }
    var shownOfflineBytes by remember(offlineBytes) { mutableLongStateOf(offlineBytes) }
    var showConfirmOffline by remember { mutableStateOf(false) }
    val cacheMb = String.format("%.1f MB", shownCacheBytes / (1024f * 1024f))
    val offlineMb = String.format("%.1f MB", shownOfflineBytes / (1024f * 1024f))

    Scaffold(
        topBar = {
            TopAppBar(title = { Text("设置", fontWeight = FontWeight.Bold) })
        }
    ) { padding ->
        Column(
            modifier = Modifier
                .fillMaxSize()
                .padding(padding)
                .verticalScroll(rememberScrollState())
                .padding(16.dp),
            verticalArrangement = Arrangement.spacedBy(12.dp)
        ) {
            Card(
                colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surface),
                modifier = Modifier.fillMaxWidth()
            ) {
                Column(modifier = Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    Text("外观主题", style = MaterialTheme.typography.titleSmall, fontWeight = FontWeight.Bold)
                    Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        ThemeMode.values().forEach { m ->
                            FilterChip(
                                selected = settings.themeMode == m,
                                onClick = { onUpdateSettings(settings.copy(themeMode = m)) },
                                label = { Text(m.label) }
                            )
                        }
                    }
                }
            }

            Card(
                colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surface),
                modifier = Modifier.fillMaxWidth()
            ) {
                Column(modifier = Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
                    Text("漫画阅读默认设置", style = MaterialTheme.typography.titleSmall, fontWeight = FontWeight.Bold)
                    Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        ReadDirection.values().forEach { d ->
                            FilterChip(
                                selected = settings.defaultDirection == d,
                                onClick = { onUpdateSettings(settings.copy(defaultDirection = d)) },
                                label = { Text(d.label) }
                            )
                        }
                    }
                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        horizontalArrangement = Arrangement.SpaceBetween,
                        verticalAlignment = Alignment.CenterVertically
                    ) {
                        Column(modifier = Modifier.weight(1f)) {
                            Text("音量键翻页")
                            Text(
                                "阅读漫画时使用手机音量上下键快速翻页",
                                style = MaterialTheme.typography.labelSmall,
                                color = MaterialTheme.colorScheme.onSurfaceVariant
                            )
                        }
                        Switch(
                            checked = settings.volumeKeyTurn,
                            onCheckedChange = { onUpdateSettings(settings.copy(volumeKeyTurn = it)) }
                        )
                    }
                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        horizontalArrangement = Arrangement.SpaceBetween,
                        verticalAlignment = Alignment.CenterVertically
                    ) {
                        Column(modifier = Modifier.weight(1f)) {
                            Text("阅读时屏幕常亮")
                            Text(
                                "防止阅读过程中自动熄屏",
                                style = MaterialTheme.typography.labelSmall,
                                color = MaterialTheme.colorScheme.onSurfaceVariant
                            )
                        }
                        Switch(
                            checked = settings.keepScreenOn,
                            onCheckedChange = { onUpdateSettings(settings.copy(keepScreenOn = it)) }
                        )
                    }
                }
            }

            Card(
                colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surface),
                modifier = Modifier.fillMaxWidth()
            ) {
                Column(modifier = Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    Text("存储缓存", style = MaterialTheme.typography.titleSmall, fontWeight = FontWeight.Bold)
                    Text(
                        "临时封面与压缩包缓存：$cacheMb（清理不影响原文件与已下载书籍）",
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.onSurfaceVariant
                    )
                    OutlinedButton(onClick = { shownCacheBytes = onClearCache() }) {
                        Text("清理临时缓存")
                    }
                    Spacer(Modifier.height(4.dp))
                    Text(
                        "远程书房离线缓存：$offlineMb（共 $offlineCount 本）",
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.onSurfaceVariant
                    )
                    OutlinedButton(
                        onClick = { showConfirmOffline = true },
                        enabled = offlineCount > 0 || shownOfflineBytes > 0L
                    ) {
                        Text("清空离线缓存")
                    }
                }
            }

            Card(
                colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surface),
                modifier = Modifier.fillMaxWidth()
            ) {
                Column(modifier = Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) {
                    Text("墨屿阅读器 · Android 客户端", style = MaterialTheme.typography.titleSmall, fontWeight = FontWeight.Bold)
                    Text(
                        "版本 1.0.0 · 专注手机端本地阅读（CBZ/ZIP/目录/PDF/EPUB/TXT/MD）与远程 MoyuWeb 书房访问。",
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.onSurfaceVariant
                    )
                }
            }
        }
    }

    if (showConfirmOffline) {
        AlertDialog(
            onDismissRequest = { showConfirmOffline = false },
            title = { Text("清空离线缓存？") },
            text = { Text("将删除从远程服务器下载到手机的 $offlineCount 本离线书籍，不会影响服务器端原文件。") },
            confirmButton = {
                TextButton(onClick = {
                    shownOfflineBytes = onClearOfflineCache()
                    showConfirmOffline = false
                }) { Text("清空") }
            },
            dismissButton = {
                TextButton(onClick = { showConfirmOffline = false }) { Text("取消") }
            }
        )
    }
}
