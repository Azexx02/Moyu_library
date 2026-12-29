package com.moyu.reader.data

import java.security.MessageDigest

object NaturalSort : Comparator<String> {
    private val tokenRegex = Regex("(\\d+)|(\\D+)")

    private fun tokenize(s: String): List<String> =
        tokenRegex.findAll(s).map { it.value }.toList()

    override fun compare(a: String, b: String): Int {
        val ta = tokenize(a)
        val tb = tokenize(b)
        val len = minOf(ta.size, tb.size)
        for (i in 0 until len) {
            val pa = ta[i]
            val pb = tb[i]
            val aIsNum = pa.isNotEmpty() && pa[0].isDigit()
            val bIsNum = pb.isNotEmpty() && pb[0].isDigit()
            val cmp = if (aIsNum && bIsNum) {
                val na = pa.trimStart('0').ifEmpty { "0" }
                val nb = pb.trimStart('0').ifEmpty { "0" }
                if (na.length != nb.length) na.length.compareTo(nb.length)
                else {
                    val v = na.compareTo(nb)
                    if (v != 0) v else pa.length.compareTo(pb.length)
                }
            } else {
                pa.lowercase().compareTo(pb.lowercase())
            }
            if (cmp != 0) return cmp
        }
        return ta.size.compareTo(tb.size)
    }
}

fun sha256Short(input: String): String {
    val digest = MessageDigest.getInstance("SHA-256").digest(input.toByteArray(Charsets.UTF_8))
    val sb = StringBuilder(24)
    for (i in 0 until 12) {
        sb.append(String.format("%02x", digest[i]))
    }
    return sb.toString()
}
