package chat.kelo.app.chat

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

/** The old-server rule of [SendCheck]: the recent messages decide whether a send that may not have arrived is stored. */
class SendCheckTest {
    private fun msg(id: Long, role: String, content: String) = StoredMessage(id = id, role = role, content = content)
    private fun ref(afterId: Long = 10, masked: Boolean = false) = SentRef(text = "안녕", sendId = "abcd-1234", afterId = afterId, secrets = if (masked) "mask" else null)

    @Test fun aSameTextUserMessageAfterTheSendIsStored() {
        assertEquals(true, SendCheck.storedOnOldServer(listOf(msg(11, "user", "안녕")), ref()))
    }

    @Test fun aSameTextMessageAtOrBeforeTheSendDoesNotCount() {
        assertEquals(false, SendCheck.storedOnOldServer(listOf(msg(10, "user", "안녕")), ref()))
        assertEquals(false, SendCheck.storedOnOldServer(listOf(msg(3, "user", "안녕")), ref()))
    }

    @Test fun anAssistantMessageDoesNotCount() {
        assertEquals(false, SendCheck.storedOnOldServer(listOf(msg(11, "assistant", "안녕")), ref()))
    }

    @Test fun aPageThatReachesBackPastTheSendAndHasNoMatchSaysNotStored() {
        val page = (100 downTo 1).map { msg(it.toLong() + 5, "assistant", "x") }   // full page, oldest id 6 <= afterId 10
        assertEquals(false, SendCheck.storedOnOldServer(page, ref(), pageSize = 100))
    }

    @Test fun aFullPageThatDoesNotReachTheSendIsUnknown() {
        val page = (1..100).map { msg(it.toLong() + 500, "assistant", "x") }   // oldest id 501 > afterId 10
        assertNull(SendCheck.storedOnOldServer(page, ref(), pageSize = 100))
    }

    @Test fun aMaskedSendIsUnknownEvenWhenTheTextIsThere() {
        assertNull(SendCheck.storedOnOldServer(listOf(msg(11, "user", "안녕")), ref(masked = true)))
    }
}
