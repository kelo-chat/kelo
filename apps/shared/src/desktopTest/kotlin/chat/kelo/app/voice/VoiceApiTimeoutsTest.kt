package chat.kelo.app.voice

import kotlin.test.Test
import kotlin.test.assertEquals

class VoiceApiTimeoutsTest {
    @Test fun speakWaitsAsLongAsTheServerMayTake() {
        assertEquals(120L, VoiceApi.SPEAK_READ_SECONDS)
        assertEquals(120L, VoiceApi.TRANSCRIBE_READ_SECONDS)
    }
}
