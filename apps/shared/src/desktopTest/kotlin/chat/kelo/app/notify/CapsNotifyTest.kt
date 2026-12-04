package chat.kelo.app.notify

import chat.kelo.app.agent.ServerNotification
import chat.kelo.app.core.KeloApi
import kotlinx.coroutines.runBlocking
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertTrue

class CapsNotifyTest {
    @Test fun bodyOfKeepsMultiLineLongBodyWhole() {
        val line1 = "## First **line**"
        val line2 = "- [Second](https://example.com) " + "a".repeat(600)
        val line3 = "Third " + "b".repeat(700)
        val line4 = "Fourth " + "c".repeat(700)
        val raw = listOf(line1, line2, line3, line4).joinToString("\n")
        val cleaned = NotifyRules.bodyOf(raw)
        assertTrue(cleaned.length > 2000)
        assertEquals(
            listOf("First line", "Second " + "a".repeat(600), "Third " + "b".repeat(700), "Fourth " + "c".repeat(700)).joinToString("\n"),
            cleaned,
        )
    }

    @Test fun nextCursorIgnoresServerLast() {
        val items = listOf(ServerNotification(id = 9, type = "task_done"))
        assertEquals(9L, NotifyRules.nextCursor(5L, items))
        assertEquals(20L, NotifyRules.nextCursor(20L, emptyList()))
    }

    @Test fun settledPathsPagesAllIdsIn200Chunks() {
        val ids = (1..250).map { "ap$it" }
        val paths = ItemIds.settledPaths(ids)
        assertEquals(2, paths.size)
        assertTrue(paths[0].startsWith("/api/notifications/settled?ids=ap1,"))
        assertTrue(paths[1].startsWith("/api/notifications/settled?ids=ap201,"))
        assertEquals(200, paths[0].substringAfter("ids=").split(',').size)
        assertEquals(50, paths[1].substringAfter("ids=").split(',').size)
    }

    @Test fun pollingPagesOldestFirstAndReachesEvery130NewNotes() = runBlocking {
        val server = MockWebServer()
        server.dispatcher = serverLike((11..140).toList())
        server.start()
        try {
            val api = KeloApi(server.url("/").toString(), "tok")
            val posted = mutableListOf<Long>()
            val cursor = NotePolling.fetchAll(api, lastPosted = 10L) { page ->
                NotifyRules.fresh(page, 10L).forEach { posted += it.id }
            }
            assertEquals(3, server.requestCount)
            assertEquals((11L..140L).toList(), posted)   // every note above 10, none skipped
            assertEquals(140L, cursor)
            assertEquals("/api/notifications?after=10&limit=50&order=asc", server.takeRequest().path)
            assertEquals("/api/notifications?after=60&limit=50&order=asc", server.takeRequest().path)
            assertEquals("/api/notifications?after=110&limit=50&order=asc", server.takeRequest().path)
        } finally {
            server.shutdown()
        }
    }

    @Test fun aFailedPageKeepsTheCursorOfThePagesBeforeIt() = runBlocking {
        val server = MockWebServer()
        val answers = serverLike((11..140).toList())
        server.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse =
                if (request.path.orEmpty().contains("after=60&")) MockResponse().setResponseCode(500) else answers.dispatch(request)
        }
        server.start()
        try {
            val api = KeloApi(server.url("/").toString(), "tok")
            val saved = mutableListOf<Long>()
            val failed = runCatching { NotePolling.fetchAll(api, lastPosted = 10L, onCursor = { saved += it }) { } }
            assertTrue(failed.isFailure)
            assertEquals(listOf(60L), saved)   // the first page is kept; the next check starts after it
        } finally {
            server.shutdown()
        }
    }

    /** Answers like the server (api/notifications.py + activity.py): newest first, oldest first with order=asc, `limit` at a time. */
    private fun serverLike(ids: List<Int>): Dispatcher = object : Dispatcher() {
        override fun dispatch(request: RecordedRequest): MockResponse {
            val query = request.path.orEmpty().substringAfter('?', "")
            val q = query.split('&').filter { it.contains('=') }.associate { it.substringBefore('=') to it.substringAfter('=') }
            val after = q["after"]?.toInt() ?: 0
            val limit = q["limit"]?.toInt() ?: 50
            val rows = ids.filter { it > after }.let { if (q["order"] == "asc") it.sorted() else it.sortedDescending() }.take(limit)
            val items = rows.joinToString(",") { id -> """{"id":$id,"type":"task_done","title":"T$id","body":"B$id","seen":false}""" }
            return MockResponse().setBody("""{"items":[$items],"unseen":${ids.size},"last_id":${ids.maxOrNull() ?: 0}}""")
        }
    }
}
