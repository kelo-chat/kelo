package chat.kelo.app.chat

import chat.kelo.app.my.CliDownload
import chat.kelo.app.my.MyFakeServer
import chat.kelo.app.my.MyFakeServer.Companion.fail
import chat.kelo.app.my.MyFakeServer.Companion.ok
import chat.kelo.app.my.MyFakeServer.Companion.until
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.SocketPolicy
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.atomic.AtomicInteger

/** The one download flow of the model page and the chat sheet (card 3 review, points 2, 3, 7, 8, 10). */
class CliDownloadFlowTest {
    private val name = "claude-subscription-directsdk-experimental"
    private val path = "/api/providers/$name/download"
    private var server: MyFakeServer? = null
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Default)

    @After fun tearDown() {
        scope.cancel()
        server?.shutdown()
    }

    private fun view(state: String, extra: String = "") =
        ok("""{"state":"$state","step":"building","can_manage":true,"started_at":1000.0,"product":"Claude Code"$extra}""")

    private fun flow(s: MyFakeServer, views: MutableList<CliDownload>, clock: () -> Double = { 0.0 }, ended: AtomicInteger = AtomicInteger()) =
        CliDownloadFlow({ s.sessions().requireApi() }, scope, onView = { _, d -> views += d }, onEnded = { ended.incrementAndGet() },
            pollMs = 10L, clock = clock)

    @Test fun theElapsedLineMovesWithThePoll() {
        val reads = AtomicInteger()
        val s = MyFakeServer { m, p, _ -> if (m == "GET" && p == path) (if (reads.incrementAndGet() < 4) view("downloading") else view("ready")) else null }
            .also { server = it }
        val ticks = ArrayDeque(listOf(1000.0, 1030.0, 1090.0, 1200.0, 1260.0, 1300.0))   // the server's started_at is 1000
        val views = CopyOnWriteArrayList<CliDownload>()
        val minutes = CopyOnWriteArrayList<Int?>()
        lateinit var f: CliDownloadFlow
        f = CliDownloadFlow({ s.sessions().requireApi() }, scope,
            onView = { _, d -> views += d; minutes += CliDownloadRules.elapsedMinutes(d.startedAt, f.now.value) },
            onEnded = {}, pollMs = 10L, clock = { synchronized(ticks) { ticks.removeFirstOrNull() ?: 1300.0 } })
        f.followRunning(mapOf(name to CliDownload(state = "downloading", startedAt = 1000.0)))
        until("followed to the end") { views.lastOrNull()?.state == "ready" }
        assertEquals(listOf(1, 2, 4, 5), minutes.toList())          // the same started_at, a new clock at every poll: the line moves
    }

    @Test fun aFailedReadKeepsFollowingAndSaysWhy() {
        val reads = AtomicInteger()
        val s = MyFakeServer { m, p, _ ->
            if (m != "GET" || p != path) null else when (reads.incrementAndGet()) {
                1 -> view("downloading")
                2 -> fail(500, "the server is restarting")
                else -> view("absent")
            }
        }.also { server = it }
        val views = CopyOnWriteArrayList<CliDownload>()
        val f = flow(s, views)
        val problems = CopyOnWriteArrayList<String>()
        f.followRunning(mapOf(name to CliDownload(state = "downloading")))
        until("followed to the end") { f.problem.value?.second?.also { problems += it }; views.lastOrNull()?.state == "absent" }
        assertTrue(reads.get() >= 3)                                  // the failed read did not end the follow
        assertTrue(problems.contains("the server is restarting"))     // and its reason was shown while it lasted
        assertNull(f.problem.value)                                   // the next good read clears the line
    }

    @Test fun aConnectionFailureKeepsFollowingToo() {
        val reads = AtomicInteger()
        val s = MyFakeServer { m, p, _ ->
            if (m != "GET" || p != path) null else when (reads.incrementAndGet()) {
                1 -> view("downloading")
                2 -> MockResponse().setSocketPolicy(SocketPolicy.DISCONNECT_AT_START)   // no answer at all
                else -> view("absent")
            }
        }.also { server = it }
        val views = CopyOnWriteArrayList<CliDownload>()
        val f = flow(s, views)
        f.followRunning(mapOf(name to CliDownload(state = "downloading")))
        until("followed to the end") { views.lastOrNull()?.state == "absent" }
        assertTrue(reads.get() >= 3)
        assertNull(f.problem.value)
    }

    @Test fun aReadThatCannotSucceedEndsTheFollowAndSaysWhy() {
        val reads = AtomicInteger()
        val s = MyFakeServer { m, p, _ ->
            if (m != "GET" || p != path) null else when (reads.incrementAndGet()) {
                1 -> view("downloading")
                else -> fail(404, "This download is not known on this Kelo server.")
            }
        }.also { server = it }
        val views = CopyOnWriteArrayList<CliDownload>()
        val f = flow(s, views)
        f.followRunning(mapOf(name to CliDownload(state = "downloading")))
        until("the reason is shown") { f.problem.value != null }
        assertEquals(name to "This download is not known on this Kelo server.", f.problem.value)
        Thread.sleep(100)
        assertEquals(2, reads.get())                                  // no more reads: the follow has ended
        assertEquals("downloading", views.last().state)               // the box keeps its last state, Cancel still works
    }

    @Test fun followingStopsWhenTheScreenCloses() {
        val reads = AtomicInteger()
        val s = MyFakeServer { m, p, _ -> if (m == "GET" && p == path) { reads.incrementAndGet(); view("downloading") } else null }.also { server = it }
        val f = flow(s, CopyOnWriteArrayList())
        f.followRunning(mapOf(name to CliDownload(state = "downloading")))
        until("polling") { reads.get() >= 2 }
        scope.cancel()
        val after = reads.get()
        Thread.sleep(100)
        assertTrue(reads.get() <= after + 1)
    }

    @Test fun aRefusedStartSaysTheServersWordsAndARetryThatWorksClearsIt() {
        val starts = AtomicInteger()
        val s = MyFakeServer { m, p, _ ->
            when {
                m == "POST" && p == path -> when (starts.incrementAndGet()) {
                    1 -> fail(409, "Not enough free space on the computer the Kelo server is installed on: 3 GB needed, 1 GB free")
                    2 -> fail(503, "Claude can't be downloaded in the app on this Kelo server.")
                    else -> view("downloading")
                }
                m == "GET" && p == path -> view("ready")
                else -> null
            }
        }.also { server = it }
        val views = CopyOnWriteArrayList<CliDownload>()
        val f = flow(s, views)
        f.start(name) {}
        until("disk refusal") { f.problem.value?.second?.startsWith("Not enough free space") == true }
        assertEquals(name, f.problem.value?.first)
        f.start(name) {}
        until("503 refusal") { f.problem.value?.second?.startsWith("Claude can't be downloaded") == true }
        f.start(name) {}
        until("started and followed") { views.lastOrNull()?.state == "ready" }
        assertNull(f.problem.value)
    }

    @Test fun aConsentFirstThenTheScreenStartsAgain() {
        val s = MyFakeServer { m, p, _ -> if (m == "POST" && p == path) fail(428, "consent_required:$name") else null }.also { server = it }
        val asked = CopyOnWriteArrayList<String>()
        val f = flow(s, CopyOnWriteArrayList())
        f.start(name) { asked += it }
        until("asked for the consent") { asked.isNotEmpty() }
        assertEquals(listOf(name), asked.toList())
        assertNull(f.problem.value)
    }

    @Test fun aDeleteReadsItsResultInTheFollowedView() {
        val deleted = AtomicInteger()
        val s = MyFakeServer { m, p, _ ->
            when {
                m == "DELETE" && p == "$path?login=1" -> { deleted.incrementAndGet(); ok("""{"ok":true,"fallback_cleared":true,"background_cleared":false,"download":{"state":"removing","can_manage":true}}""") }
                m == "GET" && p == path -> view("absent", ""","login_removed":true,"warning":"Deleted, but something was left behind (the image stays: in use)"""")
                else -> null
            }
        }.also { server = it }
        val views = CopyOnWriteArrayList<CliDownload>()
        val results = CopyOnWriteArrayList<CliDeleteResult>()
        val f = flow(s, views)
        f.delete(name, withLogin = true, mainModel = "main") { results += it }
        until("followed to the end") { views.lastOrNull()?.state == "absent" }
        assertTrue(results.single().fallbackCleared)
        assertTrue(views.last().loginRemoved)
        assertEquals("Deleted, but something was left behind (the image stays: in use)", CliDownloadRules.warningShown(views.last()))
    }

    @Test fun aMainModelDeleteRefusalIsTheAppsSentence() {
        val s = MyFakeServer { m, p, _ -> if (m == "DELETE") fail(409, "main_model_uses_download: This is your main model.") else null }.also { server = it }
        val f = flow(s, CopyOnWriteArrayList())
        f.delete(name, withLogin = false, mainModel = "APP SENTENCE") {}
        until("refused") { f.problem.value != null }
        assertEquals(name to "APP SENTENCE", f.problem.value)
        assertFalse(s.saw("DELETE $path?login=1"))
    }

    @Test fun aCancelIsSentWithoutTheSignInFlagAndALateOneIsSaid() {
        val s = MyFakeServer { m, p, _ ->
            when {
                m == "DELETE" && p == path -> ok("""{"ok":true,"download":{"state":"downloading","can_manage":true}}""")
                m == "GET" && p == path -> view("ready", ""","cancel_late":true""")
                else -> null
            }
        }.also { server = it }
        val views = CopyOnWriteArrayList<CliDownload>()
        val f = flow(s, views)
        f.cancel(name)
        until("followed to the end") { views.lastOrNull()?.state == "ready" }
        assertTrue(CliDownloadRules.lateCancelShown(views.last()))
        assertFalse(s.saw("DELETE $path?login=1"))
    }

    private val workPath = "/api/server-update/work"
    private val workOne = """{"items":[{"kind":"chat","name":"Summary","state":"running","at":1000.0,"ref":"","of":""}],"within":412}"""

    @Test fun noRestartMeansNoWorkRequest() {
        val s = MyFakeServer { _, _, _ -> null }.also { server = it }
        val f = flow(s, CopyOnWriteArrayList())
        f.askFor(name, CliDownload(state = "absent", restart = false))
        until("look ready") { f.work.value?.first == name }
        assertTrue(f.work.value!!.second is WorkLook.NotAsked)
        assertFalse(s.saw("GET $workPath"))
    }

    @Test fun aRestartReadsTheWorkWithTheMeasuredWindow() {
        val s = MyFakeServer { m, p, _ -> if (m == "GET" && p == "$workPath?within=412") ok(workOne) else null }.also { server = it }
        val f = flow(s, CopyOnWriteArrayList())
        f.askFor(name, CliDownload(state = "absent", restart = true, took = 412.5))
        until("work read") { f.work.value?.second is WorkLook.Loaded }
        assertEquals("Summary", (f.work.value!!.second as WorkLook.Loaded).items.single().name)
        assertTrue(s.saw("GET $workPath?within=412"))
    }

    @Test fun aRestartWithNoMeasureAsksWithinZero() {
        val s = MyFakeServer { m, p, _ -> if (m == "GET" && p == "$workPath?within=0") ok(workOne) else null }.also { server = it }
        val f = flow(s, CopyOnWriteArrayList())
        f.askFor(name, CliDownload(state = "absent", restart = true, took = null))
        until("work read") { f.work.value?.second is WorkLook.Loaded }
        assertTrue(s.saw("GET $workPath?within=0"))
    }

    @Test fun anUnreadableWorkListSaysSoAndTheButtonSaysAnyway() {
        for (code in listOf(500, 403)) {
            server?.shutdown()
            val s = MyFakeServer { m, p, _ -> if (m == "GET" && p.startsWith(workPath)) fail(code, "no") else null }.also { server = it }
            val f = flow(s, CopyOnWriteArrayList())
            f.askFor(name, CliDownload(state = "absent", restart = true, took = 1.0))
            until("look ended") { f.work.value?.second is WorkLook.Unknown }
            assertTrue("code $code", CliRestartRules.anyway(f.work.value!!.second))
        }
    }

    @Test fun theConfirmWaitsForTheWorkList() {
        val s = MyFakeServer { m, p, _ -> if (m == "GET" && p.startsWith(workPath)) ok(workOne) else null }.also { server = it }
        val f = flow(s, CopyOnWriteArrayList())
        f.askFor(name, CliDownload(state = "absent", restart = true, took = 1.0))
        assertFalse(f.work.value?.second is WorkLook.NotAsked)       // a restart never shows the confirm without its look (the read ends first)
        until("look ended") { f.work.value?.second is WorkLook.Loaded }
    }
}
