package chat.kelo.app.chat

import androidx.compose.ui.text.SpanStyle
import androidx.compose.ui.text.font.FontFamily
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.int
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File

/** The approval text rule (ApprovalText) against the vectors every platform shares (apps/shared/test-vectors/approval-shown.json). */
class ApprovalShownVectorsTest {
    private val doc: JsonObject by lazy {
        val start = File("").absoluteFile
        val file = generateSequence(start) { it.parentFile }.flatMap { sequenceOf(File(it, "test-vectors/approval-shown.json"), File(it, "shared/test-vectors/approval-shown.json")) }
            .firstOrNull { it.isFile } ?: error("apps/shared/test-vectors/approval-shown.json not found from $start")
        Json.parseToJsonElement(file.readText()).jsonObject
    }

    /** `0061 0301*30 0062` -> the string (an unpaired surrogate stays as the raw char: the rule turns it into U+FFFD). */
    private fun decode(spec: String): String {
        val sb = StringBuilder()
        for (tok in spec.split(' ').filter { it.isNotEmpty() }) {
            val (hex, times) = if ('*' in tok) tok.substringBefore('*') to tok.substringAfter('*').toInt() else tok to 1
            val cp = hex.toInt(16)
            repeat(times) { if (cp in 0xD800..0xDFFF) sb.append(cp.toChar()) else sb.appendCodePoint(cp) }
        }
        return sb.toString()
    }

    private fun piecesOf(v: JsonObject): List<ShownPiece> = v["pieces"]!!.jsonArray.map { p ->
        val o = p.jsonObject
        when {
            "text" in o -> ShownPiece.Text(decode(o["text"]!!.jsonPrimitive.content))
            "cp" in o -> ShownPiece.Cp(o["cp"]!!.jsonPrimitive.content.toInt(16), o["n"]!!.jsonPrimitive.int)
            "lines" in o -> ShownPiece.Lines(o["lines"]!!.jsonPrimitive.int, o["hidden"]!!.jsonPrimitive.int)
            else -> ShownPiece.Flood(o["flood"]!!.jsonPrimitive.int)
        }
    }

    @Test fun everyPlatformGivesTheVectorsOutput() {
        for (v in doc["vectors"]!!.jsonArray) {
            val o = v.jsonObject
            val name = o["name"]!!.jsonPrimitive.content
            val got = ApprovalText.pieces(decode(o["in"]!!.jsonPrimitive.content))
            assertEquals("pieces of $name", piecesOf(o), got)
            assertEquals("plain of $name", o["plain"]!!.jsonPrimitive.content, ApprovalText.plain(got))
        }
    }

    @Test fun everyRuleHasAVector() {
        val have = doc["vectors"]!!.jsonArray.map { it.jsonObject["rule"]!!.jsonPrimitive.content }.toSet()
        val need = setOf("S1", "S2", "S3", "S4", "S5", "K1", "K2", "K3", "K4", "K5", "K6", "K7", "M1", "M2", "M3", "M4", "M5")
        assertEquals(emptySet<String>(), need - have)
    }

    @Test fun theTableIsTheOneTheVectorsWereMadeWith() {
        assertEquals(doc["unicode"]!!.jsonPrimitive.content, ApprovalTextTable.VERSION)
        assertEquals(doc["table_sha256"]!!.jsonPrimitive.content, ApprovalTextTable.SHA256)
        // the data itself hashes to the pinned value (gen.py: sha256 of version, ranges, variants and tag sequences, one per line)
        val data = ApprovalTextTable.VERSION + "\n" + ApprovalTextTable.RANGES.joinToString("") + "\n" + ApprovalTextTable.VARIANTS.joinToString("") + "\n" + ApprovalTextTable.TAG_SEQUENCES
        val hex = java.security.MessageDigest.getInstance("SHA-256").digest(data.toByteArray()).joinToString("") { "%02x".format(it) }
        assertEquals(ApprovalTextTable.SHA256, hex)
        assertEquals(doc["space_run"]!!.jsonPrimitive.int, ApprovalText.SPACE_RUN)
    }

    @Test fun aMarkIsDrawnInTheMarkStyleBetweenIsolatesAndTextIsNot() {
        val style = SpanStyle(fontFamily = FontFamily.Monospace)
        val drawn = ApprovalText.drawn(ApprovalText.pieces(decode("0070 0061 0079 0020 202E 006D 006F 0063 002E 006C 0069 0076 0065 202C 0020 006E 006F 0077")), style)
        val text = drawn.text
        assertEquals("pay ⁦⟦U+202E⟧⁩moc.live⁦⟦U+202C⟧⁩ now", text)
        assertEquals(2, drawn.spanStyles.size)
        for (s in drawn.spanStyles) {
            assertEquals(FontFamily.Monospace, s.item.fontFamily)
            assertEquals('⁦', text[s.start - 1]); assertEquals('⁩', text[s.end])
            assertTrue(text.substring(s.start, s.end).startsWith("⟦U+"))
        }
    }

    /** The characters of [text] left to right as drawn (java.text.Bidi, base direction from the first strong character, UAX #9 P2-P3), without [skip]. */
    private fun visual(text: String, skip: (Char) -> Boolean): String {
        val bidi = java.text.Bidi(text, java.text.Bidi.DIRECTION_DEFAULT_LEFT_TO_RIGHT)
        val levels = ByteArray(text.length) { bidi.getLevelAt(it).toByte() }
        val chars = Array<Any>(text.length) { text[it] }
        java.text.Bidi.reorderVisually(levels, 0, chars, 0, text.length)
        return chars.map { it as Char }.filterNot(skip).joinToString("")
    }

    @Test fun aKeptDirectionMarkNeverChangesTheOrderOfAnythingOnScreen() {
        // Revision 1 (M2): the vectors with a direction mark; the drawn text with the kept marks and the same text without them read the same
        var checked = 0
        for (v in doc["vectors"]!!.jsonArray) {
            val o = v.jsonObject
            val name = o["name"]!!.jsonPrimitive.content
            if (!name.startsWith("m2-") && name != "rlm-hebrew" && name != "alm-arabic" && name != "lrm-after-latin") continue
            val drawn = ApprovalText.drawn(ApprovalText.pieces(decode(o["in"]!!.jsonPrimitive.content)), SpanStyle(fontFamily = FontFamily.Monospace)).text
            val isMark = { c: Char -> c == '\u200E' || c == '\u200F' || c == '\u061C' }
            assertEquals("order of $name", visual(drawn.filterNot(isMark), { false }), visual(drawn, isMark))
            checked++
        }
        assertTrue("the vectors with direction marks were found ($checked)", checked >= 8)
    }

    /** The work [block] does in ApprovalText (code points classified, pieces emitted): a count, not a time. */
    private fun work(block: () -> Unit): Long {
        ApprovalText.workCount = 0
        block()
        return ApprovalText.workCount
    }

    @Test fun doublingAFloodDoesNotMoreThanTriplesTheWork() {
        val cases = listOf(
            "U+200B" to { n: Int -> "a" + "\u200B".repeat(n) + "b" },
            "U+0301" to { n: Int -> "a" + "\u0301".repeat(n) + "b" },
            "short lines" to { n: Int -> "x\n".repeat(n) },                 // review M3: a million short lines was quadratic
            "short lines with marks" to { n: Int -> "x\u200B\n".repeat(n) },
        )
        val sizes = mapOf("U+200B" to 1_048_576, "U+0301" to 300_000, "short lines" to 500_000, "short lines with marks" to 250_000)
        for ((name, make) in cases) {
            val n = sizes.getValue(name)
            val small = make(n)
            val big = make(n * 2)
            val w1 = work { ApprovalText.pieces(small) }
            val w2 = work { ApprovalText.pieces(big) }
            assertTrue("$name: $n -> ${n * 2} did $w1 steps -> $w2 steps", w2 < 3 * w1)
            assertEquals(ApprovalText.pieces(small), ApprovalText.pieces(small))
        }
    }
}
