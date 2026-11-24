package chat.kelo.app.device

import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File

class PhoneReadScanTest {
    private fun source(name: String, dir: String = "device"): String {
        val f = listOf(
            File("src/main/java/chat/kelo/app/$dir/$name"),
            File("app/src/main/java/chat/kelo/app/$dir/$name"),
        ).first { it.exists() }
        return f.readText()
    }

    @Test fun noLimitsInDeviceReadersAndSync() {
        val readers = source("DeviceReaders.kt")
        val sync = source("DeviceSync.kt")
        val combined = readers + "\n" + sync
        assertFalse(combined.contains("MAX_CONTACTS"))
        assertFalse(combined.contains("MAX_MESSAGES"))
        assertFalse(combined.contains("MAX_CALLS"))
        assertFalse(Regex("""mms\(cr,\s*sinceMs,\s*\d+""").containsMatchIn(readers))
    }

    @Test fun aSizeRefusalReachesTheRowLine() {
        assertTrue(source("DeviceSync.kt").contains("tooLarge = DeviceRules.tooLarge(e)"))
        assertTrue(source("PhoneCalendar.kt", dir = "phonecal").contains("tooLarge = DeviceRules.tooLarge(e)"))
        assertTrue(source("DeviceUi.kt").contains("DeviceRules.failedText(tooLarge)"))
    }
}
