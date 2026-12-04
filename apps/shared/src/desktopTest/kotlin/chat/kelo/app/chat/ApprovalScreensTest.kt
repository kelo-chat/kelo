package chat.kelo.app.chat

import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.ui.Modifier
import androidx.compose.ui.test.ExperimentalTestApi
import androidx.compose.ui.test.captureToImage
import androidx.compose.ui.test.onRoot
import androidx.compose.ui.test.runDesktopComposeUiTest
import androidx.compose.ui.unit.dp
import androidx.compose.ui.graphics.toAwtImage
import chat.kelo.app.ui.theme.Kelo
import chat.kelo.app.ui.theme.KeloTheme
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import org.junit.Test
import java.io.File
import javax.imageio.ImageIO

/**
 * Draws the hostile vectors through the real component at the widths of a small and a normal phone, as PNG files, and measures a 1 MB value's time
 * to the first frame. Runs only when APPROVAL_SCREENS_DIR is set (it writes files); the ordinary test run skips it. This is the desktop Compose
 * renderer (Skia), not the Android emulator.
 */
class ApprovalScreensTest {
    private fun vectors(): Map<String, String> {
        val start = File("").absoluteFile
        val file = generateSequence(start) { it.parentFile }.flatMap { sequenceOf(File(it, "test-vectors/approval-shown.json"), File(it, "shared/test-vectors/approval-shown.json")) }
            .first { it.isFile }
        return Json.parseToJsonElement(file.readText()).jsonObject["vectors"]!!.jsonArray.associate { v ->
            val o = v.jsonObject
            o["name"]!!.jsonPrimitive.content to o["in"]!!.jsonPrimitive.content
        }
    }

    private fun decode(spec: String): String {
        val sb = StringBuilder()
        for (tok in spec.split(' ').filter { it.isNotEmpty() }) {
            val (hex, times) = if ('*' in tok) tok.substringBefore('*') to tok.substringAfter('*').toInt() else tok to 1
            repeat(times) { sb.appendCodePoint(hex.toInt(16).let { if (it in 0xD800..0xDFFF) 0xFFFD else it }) }
        }
        return sb.toString()
    }

    @OptIn(ExperimentalTestApi::class)
    @Test fun drawTheHostileVectors() {
        val dir = System.getenv("APPROVAL_SCREENS_DIR") ?: return
        File(dir).mkdirs()
        val all = vectors()
        val picks = listOf("rlo-site", "family-emoji", "persian-zwnj", "forged-markers", "rlm-hebrew", "alm-arabic", "m2-pay-alef-5-rlm-000", "m2-alef1-alm-000",
            "zalgo-31", "zalgo-300k", "zwsp-lines", "space-run", "spaces-32")
        for (width in listOf(320, 412)) {
            runDesktopComposeUiTest(width = width * 2, height = 2400) {   // 2 px per dp
                setContent {
                    KeloTheme(dark = false) {
                        val c = Kelo.colors
                        Column(Modifier.width(width.dp).background(c.bubble).padding(12.dp)) {
                            for (name in picks) {
                                val text = if (name == "space-run") "pay" + " ".repeat(100_000) + "now" else decode(all.getValue(name))
                                Text(name, style = MaterialTheme.typography.labelSmall, color = c.muted)
                                ApprovalValueText(text.take(400), modifier = Modifier.fillMaxWidth().padding(bottom = 10.dp))
                            }
                        }
                    }
                }
                val img = onRoot().captureToImage().toAwtImage()
                ImageIO.write(img, "png", File(dir, "approval-vectors-${width}dp.png"))
            }
        }
        // a 1 MB value: time to the first frame
        val big = "x".repeat(500_000) + "\n" + "​".repeat(100_000) + "\n" + "y ".repeat(200_000)
        val t0 = System.nanoTime()
        runDesktopComposeUiTest(width = 824, height = 1600) {
            setContent { KeloTheme(dark = false) { Column(Modifier.width(412.dp)) { ApprovalValueText(big) } } }
            onRoot().captureToImage()
            File(dir, "one-megabyte-first-frame-ms.txt").writeText(((System.nanoTime() - t0) / 1_000_000).toString() + " ms (desktop renderer, 1 MB value)\n")
        }
    }
}
