package com.moyu.reader.data

import com.google.gson.JsonParser
import com.moyu.reader.model.ParsedMeta
import org.w3c.dom.Element
import java.io.ByteArrayInputStream
import javax.xml.parsers.DocumentBuilderFactory

object MetadataParser {
    private val stripExtRegex = Regex("\\.(cbz|zip|cbr|rar|cb7|7z|pdf|epub|txt|md)$", RegexOption.IGNORE_CASE)
    private val bracketAuthorRegex = Regex("^\\[([^\\]]+)\\]\\s*(.+)$")
    private val leadingEventRegex = Regex("^\\([^\\)]+\\)\\s*")

    fun parseComicName(rawName: String): ParsedMeta {
        var name = stripExtRegex.replace(rawName.trim(), "").trim()
        name = leadingEventRegex.replace(name, "").trim()
        val m = bracketAuthorRegex.find(name)
        return if (m != null) {
            val author = m.groupValues[1].trim()
            val title = m.groupValues[2].trim().ifEmpty { name }
            ParsedMeta(title = title, author = author)
        } else {
            ParsedMeta(title = name.ifEmpty { rawName })
        }
    }

    fun parseComicInfoXml(bytes: ByteArray): ParsedMeta {
        var title = ""
        var series = ""
        var writer = ""
        var penciller = ""
        var summary = ""
        var language = ""
        val tags = mutableListOf<String>()

        try {
            val dbf = DocumentBuilderFactory.newInstance().apply {
                isNamespaceAware = false
                try { setFeature("http://apache.org/xml/features/disallow-doctype-decl", true) } catch (_: Exception) {}
                try { setFeature("http://xml.org/sax/features/external-general-entities", false) } catch (_: Exception) {}
                try { setFeature("http://xml.org/sax/features/external-parameter-entities", false) } catch (_: Exception) {}
            }
            val doc = dbf.newDocumentBuilder().parse(ByteArrayInputStream(bytes))
            val nodes = doc.getElementsByTagName("*")
            for (i in 0 until nodes.length) {
                val el = nodes.item(i) as? Element ?: continue
                val value = el.textContent?.trim() ?: ""
                if (value.isEmpty()) continue
                when (el.tagName.substringAfterLast(':').lowercase()) {
                    "title" -> if (title.isEmpty()) title = value
                    "series" -> if (series.isEmpty()) series = value
                    "writer" -> if (writer.isEmpty()) writer = value
                    "penciller" -> if (penciller.isEmpty()) penciller = value
                    "summary" -> if (summary.isEmpty()) summary = value
                    "languageiso", "language" -> if (language.isEmpty()) language = value
                    "genre", "tags" -> {
                        value.split(',', ';', '，')
                            .map { it.trim() }
                            .filter { it.isNotEmpty() }
                            .forEach { if (!tags.contains(it)) tags.add(it) }
                    }
                }
            }
        } catch (_: Exception) {
            return ParsedMeta()
        }

        return ParsedMeta(
            title = title.ifEmpty { series },
            author = writer.ifEmpty { penciller },
            summary = summary,
            language = language,
            tags = tags
        )
    }

    fun parseInfoJson(bytes: ByteArray): ParsedMeta {
        return try {
            val raw = String(bytes, Charsets.UTF_8)
            val obj = JsonParser.parseString(raw).asJsonObject
            fun str(vararg keys: String): String {
                for (k in keys) {
                    val el = obj.get(k)
                    if (el != null && el.isJsonPrimitive) {
                        val s = el.asString.trim()
                        if (s.isNotEmpty()) return s
                    }
                }
                return ""
            }
            val tags = mutableListOf<String>()
            val tagsEl = obj.get("tags") ?: obj.get("genre")
            if (tagsEl != null) {
                when {
                    tagsEl.isJsonArray -> {
                        tagsEl.asJsonArray.forEach { el ->
                            if (el.isJsonPrimitive) {
                                val t = el.asString.trim()
                                if (t.isNotEmpty() && !tags.contains(t)) tags.add(t)
                            }
                        }
                    }
                    tagsEl.isJsonPrimitive -> {
                        tagsEl.asString.split(',', ';', '，')
                            .map { it.trim() }
                            .filter { it.isNotEmpty() }
                            .forEach { if (!tags.contains(it)) tags.add(it) }
                    }
                }
            }
            ParsedMeta(
                title = str("title", "name"),
                author = str("author", "artist", "writer"),
                summary = str("summary", "description", "intro"),
                language = str("language", "lang"),
                tags = tags
            )
        } catch (_: Exception) {
            ParsedMeta()
        }
    }

    fun mergeMeta(base: ParsedMeta, sidecar: ParsedMeta?): ParsedMeta {
        if (sidecar == null) return base
        val mergedTags = LinkedHashSet<String>()
        mergedTags.addAll(base.tags)
        mergedTags.addAll(sidecar.tags)
        return ParsedMeta(
            title = sidecar.title.ifEmpty { base.title },
            author = sidecar.author.ifEmpty { base.author },
            summary = sidecar.summary.ifEmpty { base.summary },
            language = sidecar.language.ifEmpty { base.language },
            tags = mergedTags.toList()
        )
    }
}
