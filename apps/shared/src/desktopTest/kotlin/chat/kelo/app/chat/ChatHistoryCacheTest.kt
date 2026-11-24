package chat.kelo.app.chat

import kotlin.test.Test
import kotlin.test.assertEquals

class ChatHistoryCacheTest {
    @Test fun everyMessageWithinTheBudgetIsKept() {
        assertEquals(450, ChatHistoryCache.trim((1L..450L).map { StoredMessage(it, "user", "m$it") }).size)
    }
}
