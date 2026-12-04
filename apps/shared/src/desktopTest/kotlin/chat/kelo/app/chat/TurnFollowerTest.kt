package chat.kelo.app.chat

import chat.kelo.app.core.ApiError
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.awaitCancellation
import kotlinx.coroutines.launch
import kotlinx.coroutines.test.advanceUntilIdle
import kotlinx.coroutines.test.runTest
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Test

/** A scripted server: each poll takes the next answer (a TurnPoll, or a Throwable to throw). */
private class FakeTurnApi(vararg answers: Any) : TurnApi {
    val queue = ArrayDeque(answers.toList())
    val polls = mutableListOf<Int>()
    val stopped = mutableListOf<String>()
    var started: Pair<String, String>? = null
    var hangWhenEmpty: CompletableDeferred<Unit>? = null
    val clientIds = mutableListOf<String?>()
    var startAnswer = "t1"

    override suspend fun start(text: String, timezone: String, answers: List<ReplyAnswer>, secrets: String?, attachments: List<String>, autoText: Boolean, call: String?, clientMessageId: String?): String {
        clientIds += clientMessageId
        return start(text, timezone).let { startAnswer }
    }

    override suspend fun start(text: String, timezone: String): String {
        started = text to timezone
        return startAnswer
    }

    override suspend fun poll(id: String, after: Int): TurnPoll {
        polls += after
        if (queue.isEmpty()) {
            hangWhenEmpty?.complete(Unit)
            awaitCancellation()
        }
        return when (val a = queue.removeFirst()) {
            is TurnPoll -> a
            is Throwable -> throw a
            else -> error("bad script")
        }
    }

    override suspend fun stop(id: String) {
        stopped += id
    }
}

@OptIn(ExperimentalCoroutinesApi::class)
class TurnFollowerTest {
    private val sleeps = mutableListOf<Long>()
    private fun follower(api: TurnApi) = TurnFollower(api) { sleeps += it }

    @Test fun followsFromNextUntilDone() = runTest {
        val api = FakeTurnApi(
            TurnPoll(listOf(TurnEvent.Thinking, TurnEvent.Text("안")), next = 2, done = false),
            TurnPoll(emptyList(), next = 2, done = false),
            TurnPoll(listOf(TurnEvent.Text("녕"), TurnEvent.Done(1, 2, 1)), next = 4, done = true),
        )
        val seen = mutableListOf<TurnEvent>()
        follower(api).talk("hi", "Asia/Seoul") { seen += it }
        assertEquals("hi" to "Asia/Seoul", api.started)
        assertEquals(listOf(0, 2, 2), api.polls)
        assertEquals(4, seen.size)
        assertTrue(api.stopped.isEmpty())
    }

    /** Records the line changes the follower makes. */
    private class RecordingLine : FollowLine {
        val calls = mutableListOf<String>()
        override fun down() { calls += "down" }
        override fun up() { calls += "up" }
    }

    @Test fun retriesTransientFailuresAndReportsTheLineDownThenUp() = runTest {
        val api = FakeTurnApi(
            TurnPoll(listOf(TurnEvent.Text("a")), next = 1, done = false),
            ApiError(ApiError.NO_RESPONSE, "offline"),
            ApiError(502, "bad gateway"),
            ApiError(429, "slow down"),
            IllegalStateException("unreadable body"),
            TurnPoll(listOf(TurnEvent.Text("b")), next = 2, done = true),
        )
        val seen = mutableListOf<TurnEvent>()
        val line = RecordingLine()
        follower(api).talk("x", "UTC", line = line) { seen += it }
        assertEquals(listOf(TurnEvent.Text("a"), TurnEvent.Text("b")), seen)   // no reconnecting row, ever
        assertEquals(listOf("down", "up"), line.calls)                       // once per series, not per attempt
        assertEquals(listOf(0, 1, 1, 1, 1, 1), api.polls)   // a failed request is made again from the same place
        assertEquals(listOf(500L, 1000L, 2000L, 4000L), sleeps)
    }

    @Test fun failureCountResetsAfterAnAnswer() = runTest {
        val api = FakeTurnApi(
            ApiError(500, "x"),
            TurnPoll(emptyList(), next = 0, done = false),
            ApiError(500, "x"),
            TurnPoll(emptyList(), next = 0, done = true),
        )
        val seen = mutableListOf<TurnEvent>()
        follower(api).talk("x", "UTC") { seen += it }
        assertTrue(seen.isEmpty())   // never two failures in a row: no reconnecting notice
        assertEquals(listOf(500L, 500L), sleeps)
    }

    @Test fun backoffGrowsToTheSixtySecondSilenceLimit() {
        assertEquals(listOf(500L, 1000L, 2000L, 4000L, 8000L, 16000L, 32000L), (1..7).map { TurnFollower.backoff(it) })
        assertEquals(KeloTurnSilence.MS, TurnFollower.backoff(8))
        assertEquals(KeloTurnSilence.MS, TurnFollower.backoff(29))
    }

    @Test fun keepsTryingPassingFailuresWithoutGivingUp() = runTest {
        // about 30 minutes of failures in a row: the reply is still followed, and it is not an error
        val api = FakeTurnApi(*Array<Any>(200) { ApiError(503, "down") }, TurnPoll(listOf(TurnEvent.Text("back")), next = 1, done = true))
        val seen = mutableListOf<TurnEvent>()
        follower(api).talk("x", "UTC") { seen += it }
        assertEquals(listOf(TurnEvent.Text("back")), seen)
        assertEquals(201, api.polls.size)
        assertEquals(KeloTurnSilence.MS, sleeps.last())
    }

    @Test fun permanentErrorsAreNotRetried() = runTest {
        val api = FakeTurnApi(ApiError(404, "that reply is gone"))
        try {
            follower(api).talk("x", "UTC") {}
            fail()
        } catch (e: ApiError) {
            assertEquals("that reply is gone", e.detail)
        }
        assertEquals(1, api.polls.size)
        assertTrue(sleeps.isEmpty())
    }

    @Test fun transientRule() {
        assertTrue(TurnFollower.isTransient(ApiError(0, "")))
        assertTrue(TurnFollower.isTransient(ApiError(408, "")))
        assertTrue(TurnFollower.isTransient(ApiError(429, "")))
        assertTrue(TurnFollower.isTransient(ApiError(500, "")))
        assertTrue(TurnFollower.isTransient(RuntimeException()))
        assertTrue(!TurnFollower.isTransient(ApiError(400, "")))
        assertTrue(!TurnFollower.isTransient(ApiError(401, "")))
        assertTrue(!TurnFollower.isTransient(ApiError(404, "")))
    }

    @Test fun cancellingStopsTheTurnOnTheServer() = runTest {
        val waiting = CompletableDeferred<Unit>()
        val api = FakeTurnApi(TurnPoll(listOf(TurnEvent.Thinking), next = 1, done = false)).apply { hangWhenEmpty = waiting }
        val job = launch { follower(api).talk("x", "UTC") {} }
        waiting.await()
        job.cancel()
        advanceUntilIdle()
        assertTrue(job.isCancelled)
        assertEquals(listOf("t1"), api.stopped)
    }

    @Test fun aLineThatComesBackAtOnceIsNotReportedAsDown() = runTest {
        val api = FakeTurnApi(TurnPoll(emptyList(), next = 0, done = true))
        val line = RecordingLine()
        follower(api).talk("x", "UTC", line = line) {}
        assertEquals(emptyList<String>(), line.calls)
    }

    @Test fun theStartCarriesTheClientMessageIdAndAnEmptyAnswerIsEndedAway() = runTest {
        val api = FakeTurnApi(TurnPoll(emptyList(), next = 0, done = true))
        follower(api).talk("x", "UTC", clientMessageId = "abcd-1234-efgh") {}
        assertEquals(listOf<String?>("abcd-1234-efgh"), api.clientIds)
        val again = FakeTurnApi()
        again.startAnswer = ""   // the server: "again", and the reply is over
        val end = follower(again).talk("x", "UTC", clientMessageId = "abcd-1234-efgh") {}
        assertEquals(FollowEnd.EndedAway, end)
        assertTrue(again.polls.isEmpty())
    }

    @Test fun aReplyThatEndedWhileAwayIsNotAnError() = runTest {
        val api = FakeTurnApi(
            TurnPoll(listOf(TurnEvent.Text("a")), next = 1, done = false),
            ApiError(ApiError.NO_RESPONSE, "offline"),
            ApiError(404, "that reply is gone"),
        )
        val seen = mutableListOf<TurnEvent>()
        val end = follower(api).follow("t1") { seen += it }
        assertEquals(FollowEnd.EndedAway, end)
        assertEquals(listOf(TurnEvent.Text("a")), seen)
    }

    @Test fun aFirstAnswerOfNotFoundStillThrows() = runTest {
        val api = FakeTurnApi(ApiError(404, "unknown"))
        try {
            follower(api).follow("t1") {}
            fail()
        } catch (e: ApiError) {
            assertEquals(404, e.status)
        }
    }
}

class ReconnectRulesTest {
    @Test fun theLineShowsOnlyAfterTheDelay() {
        assertEquals(15_000L, ReconnectRules.NOTICE_AFTER_MS)   // owner decision 2026-11-29 (item 34)
        assertTrue(!ReconnectRules.showLine(ReconnectRules.NOTICE_AFTER_MS - 1))
        assertTrue(ReconnectRules.showLine(ReconnectRules.NOTICE_AFTER_MS))
    }

    @Test fun onlyTimeOnScreenCounts() {
        val t = LineDownTimer()
        assertTrue(!t.tick(1_000, down = true, visible = true))   // first tick after a start: nothing counted yet
        repeat(14) { assertTrue(!t.tick(1_000, down = true, visible = true)) }   // 14 s counted
        assertTrue(t.tick(1_000, down = true, visible = true))   // 15 s counted: the line shows
    }

    @Test fun aReturnRestartsTheCountAndTimeAwayIsNotCounted() {
        val t = LineDownTimer()
        t.tick(1_000, down = true, visible = true)
        repeat(40) { t.tick(1_000, down = true, visible = false) }   // away 40 s
        assertTrue(!t.tick(1_000, down = true, visible = true))   // the return tick counts nothing
        repeat(14) { assertTrue(!t.tick(1_000, down = true, visible = true)) }
        assertTrue(t.tick(1_000, down = true, visible = true))
    }

    @Test fun aLineUpClearsTheLine() {
        val t = LineDownTimer()
        t.tick(1_000, down = true, visible = true)
        repeat(20) { t.tick(1_000, down = true, visible = true) }
        assertTrue(!t.tick(1_000, down = false, visible = true))
    }
}

/** The follower while the app is away or back: a failed try waits for the next wake; on screen the wait grows. */
@OptIn(ExperimentalCoroutinesApi::class)
class TurnFollowerReturnTest {
    private var now = 1_000_000L
    private var visible = true
    private val sleeps = mutableListOf<Long>()
    private val wakes = kotlinx.coroutines.channels.Channel<Unit>(kotlinx.coroutines.channels.Channel.UNLIMITED)
    private fun follower(api: TurnApi) = TurnFollower(api, { now }, visible = { visible }, wake = { wakes.receive() }) { sleeps += it }

    @org.junit.Before fun setup() { SocketGate.reset(); visible = true }

    @Test fun aFailedTryWhileAwayWaitsForTheNextWake() = runTest {
        visible = false
        val api = FakeTurnApi(ApiError(503, "down"), TurnPoll(listOf(TurnEvent.Text("back")), next = 1, done = true))
        val seen = mutableListOf<TurnEvent>()
        val job = launch { follower(api).talk("x", "UTC") { seen += it } }
        advanceUntilIdle()
        assertEquals(listOf(0), api.polls)   // one try, then nothing
        assertTrue(sleeps.isEmpty())
        assertFalse(job.isCompleted)
        visible = true
        wakes.send(Unit)
        advanceUntilIdle()
        assertTrue(job.isCompleted)
        assertEquals(listOf(0, 0), api.polls)
        assertEquals(listOf(TurnEvent.Text("back")), seen)
    }

    @Test fun onScreenTheWaitGrowsUpToSixtySeconds() = runTest {
        val api = FakeTurnApi(*Array<Any>(10) { ApiError(503, "down") }, TurnPoll(emptyList(), next = 0, done = true))
        follower(api).talk("x", "UTC") {}
        assertEquals(listOf(500L, 1000L, 2000L, 4000L, 8000L, 16000L, 32000L, 60000L, 60000L, 60000L), sleeps)
    }

    /** Answers its first poll, then hangs on the second (a dead line), then finishes the reply. */
    private class DeadLinePolls : TurnApi {
        val polls = mutableListOf<Int>()
        val hung = CompletableDeferred<Unit>()
        override suspend fun start(text: String, timezone: String) = "t1"
        override suspend fun poll(id: String, after: Int): TurnPoll {
            polls += after
            return when (polls.size) {
                1 -> TurnPoll(listOf(TurnEvent.Text("a")), next = 1, done = false)
                2 -> { hung.complete(Unit); awaitCancellation() }
                else -> TurnPoll(emptyList(), next = 1, done = true)
            }
        }
        override suspend fun stop(id: String) {}
    }

    @Test fun aLongPollOnADeadLineIsCutAtTheReturnAndPolledAgainWithoutATry() = runTest {
        val api = DeadLinePolls()
        val job = launch { follower(api).talk("x", "UTC") {} }
        api.hung.await()
        now += TurnFollower.STALE_ON_WAKE_MS + 1
        wakes.send(Unit)
        advanceUntilIdle()
        assertTrue(job.isCompleted)
        assertEquals(listOf(0, 1, 1), api.polls)
        assertTrue(sleeps.isEmpty())
    }
}
