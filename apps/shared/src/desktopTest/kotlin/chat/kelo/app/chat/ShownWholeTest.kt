package chat.kelo.app.chat

import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import org.junit.Assert.assertEquals
import org.junit.Test

/** Round 4: a tool's detail (what a call was about) is kept whole; the chip's list wraps it, nothing is cut at 60 characters. */
class ShownWholeTest {
    @Test fun aToolCallsDetailIsKeptWhole() {
        val query = "제주도 여행 항공권 가격 비교 " + "x".repeat(150)
        assertEquals(query, ChatReducer.detailOf(buildJsonObject { put("query", query) }))
    }
}
