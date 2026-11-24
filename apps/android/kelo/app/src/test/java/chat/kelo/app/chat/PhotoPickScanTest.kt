package chat.kelo.app.chat

import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File

class PhotoPickScanTest {
    private fun source(): String {
        val f = listOf(
            File("src/main/java/chat/kelo/app/chat/ChatScreen.kt"),
            File("app/src/main/java/chat/kelo/app/chat/ChatScreen.kt"),
        ).first { it.exists() }
        return f.readText()
    }

    @Test fun thePickerAndPasteTakeEveryPhoto() {
        val text = source()
        assertFalse(text.contains("MAX_PHOTOS"))
        assertTrue(text.contains("PickMultipleVisualMedia()"))
        val pasteLine = text.lines().first { it.contains("PastedImages.receiver") }
        assertFalse(pasteLine.contains(".take("))
    }
}
