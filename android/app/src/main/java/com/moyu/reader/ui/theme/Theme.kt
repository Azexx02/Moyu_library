package com.moyu.reader.ui.theme

import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.darkColorScheme
import androidx.compose.material3.lightColorScheme
import androidx.compose.runtime.Composable
import androidx.compose.ui.graphics.Color
import com.moyu.reader.model.ThemeMode

val MoyuOrange = Color(0xFFFF673F)
val MoyuAccentLight = Color(0xFFB64020)
val MoyuAccentDark = Color(0xFFFF916E)

private val LightColors = lightColorScheme(
    primary = MoyuAccentLight,
    onPrimary = Color.White,
    primaryContainer = Color(0xFFFFE5DC),
    onPrimaryContainer = Color(0xFF4A1405),
    secondary = Color(0xFF2C7A56),
    onSecondary = Color.White,
    background = Color(0xFFF6F4ED),
    onBackground = Color(0xFF212625),
    surface = Color(0xFFFFFEFA),
    onSurface = Color(0xFF212625),
    surfaceVariant = Color(0xFFEFEDE5),
    onSurfaceVariant = Color(0xFF666D68),
    outline = Color(0xFFDBD9D0)
)

private val DarkColors = darkColorScheme(
    primary = MoyuAccentDark,
    onPrimary = Color(0xFF201D19),
    primaryContainer = Color(0xFF5A2A1A),
    onPrimaryContainer = Color(0xFFFFDBCF),
    secondary = Color(0xFF79D2A6),
    onSecondary = Color(0xFF0E2B1E),
    background = Color(0xFF171B1C),
    onBackground = Color(0xFFF1ECE1),
    surface = Color(0xFF25292A),
    onSurface = Color(0xFFF1ECE1),
    surfaceVariant = Color(0xFF363B3B),
    onSurfaceVariant = Color(0xFFB7B9B2),
    outline = Color(0xFF474D4D)
)

@Composable
fun MoyuReaderTheme(
    themeMode: ThemeMode,
    content: @Composable () -> Unit
) {
    val dark = when (themeMode) {
        ThemeMode.SYSTEM -> isSystemInDarkTheme()
        ThemeMode.LIGHT -> false
        ThemeMode.DARK -> true
    }
    MaterialTheme(
        colorScheme = if (dark) DarkColors else LightColors,
        content = content
    )
}
