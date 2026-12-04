package chat.kelo.app.core

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

/** Lists that page to the end: a limit-only server list asks one more page each time; a before_id list asks older rows from the last id. */
class ListPagingTest {
    @Test fun aFullPageAsksOneMorePage() = assertEquals(40, ListPaging.nextLimit(asked = 20, got = 20, page = 20))

    @Test fun aShortPageIsTheEnd() = assertNull(ListPaging.nextLimit(asked = 20, got = 7, page = 20))

    @Test fun aLimitListReachesTheEnd() {
        val runs = (45 downTo 1).toList()                   // newest first, as the server returns them
        var asked = 20
        var got = runs.take(asked)
        while (true) {
            asked = ListPaging.nextLimit(asked, got.size, page = 20) ?: break
            got = runs.take(asked)
        }
        assertEquals(runs, got)
    }

    @Test fun aBeforeIdListReachesTheEnd() {
        val payments = (45L downTo 1L).toList()             // newest first
        val all = mutableListOf<Long>()
        var before: Long? = null
        while (true) {
            val page = payments.filter { before == null || it < before }.take(20)
            all += page
            before = ListPaging.nextBefore(asked = 20, ids = page) ?: break
        }
        assertEquals(payments, all)
    }

    @Test fun aShortBeforeIdPageIsTheEnd() = assertNull(ListPaging.nextBefore(asked = 20, ids = listOf(5L, 4L)))
}
