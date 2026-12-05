package chat.kelo.app.chat

import chat.kelo.app.Caches
import chat.kelo.app.core.AesGcmCipher
import chat.kelo.app.core.KeyValueStore
import chat.kelo.app.core.ScreenCache
import chat.kelo.app.core.SecureStore
import chat.kelo.app.core.Session
import chat.kelo.app.core.Sessions
import java.util.concurrent.Executor
import java.util.concurrent.atomic.AtomicInteger
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.test.UnconfinedTestDispatcher
import kotlinx.coroutines.test.resetMain
import kotlinx.coroutines.test.setMain
import okhttp3.OkHttpClient
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest
import okhttp3.mockwebserver.SocketPolicy
import org.junit.After
import org.junit.Assert.fail
import org.junit.Before
import org.junit.Test
import java.nio.file.Files
import javax.crypto.KeyGenerator

/**
 * The line to the server and the "user is back" path (brief section 3): the status line shows the trouble only on screen and only after
 * the line has been down for a while; a reply that failed on the line is never a row and never a second send; a reply that ended while
 * away loads without an error; opening a message while a reply runs waits for its end; a reply this phone started is picked up again
 * on return only while the server runs it.
 */
@OptIn(ExperimentalCoroutinesApi::class)
class ChatResumeTest {
    private val vms = chat.kelo.app.TestViewModels()
    private lateinit var server: MockWebServer
    private val requests = java.util.concurrent.CopyOnWriteArrayList<RecordedRequest>()
    private val polls = AtomicInteger()
    /** every request the server got, with the milliseconds since the test started: the evidence a failed assert prints */
    private val log = java.util.concurrent.CopyOnWriteArrayList<String>()
    @Volatile private var t0 = System.currentTimeMillis()
    private fun ms() = System.currentTimeMillis() - t0

    /** what GET /api/turns/t1 answers, by the poll's number (1, 2, ...) */
    @Volatile private var poll: (Int) -> MockResponse = { MockResponse().setResponseCode(503).setBody("""{"detail":"down"}""") }
    /** what POST /api/turns answers (the default: the reply starts) */
    @Volatile private var postTurn: () -> MockResponse = { MockResponse().setBody("""{"id":"t1"}""") }
    /** GET /api/agent/status */
    @Volatile private var status = """{"busy":false,"running":[]}"""
    /** GET /api/messages/by-client-id/{id} (the server with message ids; the default: nothing stored) */
    @Volatile private var lookup: (String) -> MockResponse = { MockResponse().setBody(notStored) }
    /** GET /api/messages?limit=100 (the newest page; an older server's check reads it). GET /api/messages?limit=1 answers its last message,
     * so the two always agree, as on a real server. */
    @Volatile private var page = "[]"
    /** When set, GET /api/chat/views and GET /api/messages/around wait here (after saying they arrived) until the test lets them go. */
    @Volatile private var viewsHold: java.util.concurrent.CountDownLatch? = null
    @Volatile private var viewsArrived = java.util.concurrent.CountDownLatch(1)
    @Volatile private var aroundHold: java.util.concurrent.CountDownLatch? = null
    @Volatile private var aroundArrived = java.util.concurrent.CountDownLatch(1)
    /** the bodies of the POSTs to /api/turns, in order */
    private val postBodies = java.util.concurrent.CopyOnWriteArrayList<String>()

    /** A platform the test drives: the clock (uptime) and whether the app is on screen. */
    private class FakePlatform : ChatPlatform {
        @Volatile var now = 0L
        @Volatile var on = true
        override fun uptimeMs() = now
        override fun visible() = on
    }

    private val platform = FakePlatform()

    /** The last message of a page, as the one-message page. */
    private fun newestOf(page: String): String {
        val all = kotlinx.serialization.json.Json.parseToJsonElement(page) as kotlinx.serialization.json.JsonArray
        return kotlinx.serialization.json.JsonArray(all.takeLast(1)).toString()
    }

    /**
     * What a real server says once it has accepted the send (a POST that answered with a turn): the message is stored with its client id
     * and shows in every page, and a lookup of it names the turn (done here, so nothing is followed twice). Called from the mock's POST
     * answer, so the lookup and the pages change at the moment the server accepts, never before.
     */
    private fun accepted(body: String = "") {
        val id = clientIdOf(body.ifEmpty { synchronized(postBodies) { postBodies.lastOrNull().orEmpty() } })
        lookup = { MockResponse().setBody(stored("", "done")) }
        page = """[{"id":7,"role":"user","content":"안녕","client_message_id":"$id"}]"""
    }

    private class MapStore : KeyValueStore {
        val map = HashMap<String, String>()
        override fun getString(key: String) = map[key]
        override fun putString(key: String, value: String) { map[key] = value }
        override fun remove(key: String) { map.remove(key) }
    }

    private val key = KeyGenerator.getInstance("AES").apply { init(256) }.generateKey()
    private val dir = Files.createTempDirectory("resume").toFile()

    @Before fun start() {
        t0 = System.currentTimeMillis()
        Dispatchers.setMain(UnconfinedTestDispatcher())
        SocketGate.reset()
        server = MockWebServer()
        server.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                log += "+${ms()}ms " + request.method + " " + request.path
                requests += request
                val path = request.path.orEmpty()
                if (request.method == "POST" && path == "/api/turns") postBodies += request.body.clone().readUtf8()
                return when {
                    request.method == "POST" && path == "/api/turns" -> postTurn()
                    request.method == "GET" && path.startsWith("/api/messages/by-client-id/") -> lookup(path.substringAfterLast('/'))
                    request.method == "GET" && path == "/api/messages?limit=100" -> MockResponse().setBody(page)
                    request.method == "GET" && path.startsWith("/api/turns/t1?") -> poll(polls.incrementAndGet())
                    request.method == "GET" && path.startsWith("/api/turns/t1/ws") -> MockResponse().setResponseCode(404).setBody("""{"detail":"no"}""")
                    request.method == "GET" && path == "/api/messages?limit=1" -> MockResponse().setBody(newestOf(page))
                    request.method == "GET" && path.startsWith("/api/chat/views") -> {
                        viewsHold?.let { viewsArrived.countDown(); it.await() }
                        MockResponse().setResponseCode(404).setBody("""{"detail":"no"}""")
                    }
                    request.method == "GET" && path.startsWith("/api/messages/around") -> {
                        aroundHold?.let { aroundArrived.countDown(); it.await() }
                        MockResponse().setBody("""[{"id":31,"role":"assistant","content":"찾은 글"}]""")
                    }
                    request.method == "GET" && path.startsWith("/api/messages") -> MockResponse().setBody("[]")
                    request.method == "GET" && path == "/api/agent/status" -> MockResponse().setBody(status)
                    request.method == "GET" && path == "/api/providers" -> MockResponse().setBody("[]")
                    request.method == "GET" && path == "/api/approvals/pending" -> MockResponse().setBody("""{"items":[]}""")
                    else -> MockResponse().setResponseCode(404).setBody("""{"detail":"no"}""")
                }
            }
        }
        server.start()
    }

    @After fun stop() {
        vms.clear()
        // the calls still open at the end are cut here; a server that is slow to close is not a failure of the test that has passed
        client.dispatcher.cancelAll()
        client.connectionPool.evictAll()
        runCatching { server.shutdown() }
        Dispatchers.resetMain()
        dir.deleteRecursively()
    }

    /**
     * The app's client without OkHttp's own retry on a connection failure: a POST the mock server cut is not sent a second time by OkHttp
     * (the send is counted once, so a lost send is a lost send; the app's own retry carries the same client_message_id).
     *
     * No idle pool: a connection the mock server cut after a request is never offered to the next request. Windows keeps such a socket
     * in the pool as if it were alive, so the app's repeat (or retry) of the send reused a dead socket there and failed; on every OS the
     * next request now opens its own connection.
     */
    private val client: OkHttpClient by lazy { testClient() }
    private fun testClient(): OkHttpClient = OkHttpClient.Builder()
        .retryOnConnectionFailure(false)
        .connectionPool(okhttp3.ConnectionPool(0, 1, java.util.concurrent.TimeUnit.MILLISECONDS))
        .build()

    private fun sessions(): Sessions =
        Sessions(SecureStore(MapStore(), AesGcmCipher { key }), client, ScreenCache(dir, AesGcmCipher { key }, Executor { it.run() }), requireE2e = false)
            .apply { signIn(Session(server.url("/").newBuilder().host("127.0.0.1").build().toString().trimEnd('/'), "tok-0123456789abcdef")) }

    private fun vm(s: Sessions = sessions()): ChatViewModel = vms.make { ChatViewModel(s, platform = platform) }.also { watched = it }

    /** The chat the test drives (the last one [vm] made): what it showed is recorded on every tick of a wait. */
    @Volatile private var watched: ChatViewModel? = null

    /** One line of what the chat showed: busy, reconnecting, loaded and the error kinds on screen. */
    private fun shownNow(): String {
        val vm = watched ?: return ""
        val st = vm.state.value
        return "busy=${st.busy} reconnecting=${st.reconnecting} loaded=${st.loaded} errors=${errors(vm).map { it.error::class.simpleName }}"
    }

    /** The records of the waits of this test (name and what the chat showed tick by tick, with the ms), for the asserts that follow. */
    private val records = java.util.concurrent.CopyOnWriteArrayList<String>()

    /** What a failed assert prints: every wait's record and every request with its time. */
    private fun evidence(): String = "\n  waits: " + records.joinToString(" | ") + "\n  requests: " + log.toList()

    /**
     * Waits for [cond], polling every 10 ms, and never returns the chat to the app: a return is a call of [back] where the scenario is
     * "the owner comes back". Every tick records what the chat showed ([shownNow]) with its ms; the record is returned, so a test can
     * assert that a short-lived state was on screen even when a later tick has replaced it, and it is kept for [evidence].
     */
    private fun until(what: String, cond: () -> Boolean): List<String> {
        val end = System.currentTimeMillis() + 8000
        val seen = mutableListOf<String>()
        var last = ""
        fun store() { records.removeAll { it.startsWith("$what: ") }; records += "$what: " + seen.takeLast(12) }
        while (true) {
            val now = shownNow()
            if (last != now) { last = now; seen += "+${ms()}ms $now" }
            if (cond()) { store(); return seen.map { it.substringAfter("ms ") } }
            if (System.currentTimeMillis() > end) { store(); fail("timed out waiting for $what" + evidence()) }
            Thread.sleep(10)
        }
    }

    // the asserts of the class: a failed one carries the evidence of the waits before it
    private fun assertTrue(message: String, cond: Boolean) { if (!cond) fail(message + evidence()) }
    private fun assertTrue(cond: Boolean) { if (!cond) fail("assertTrue failed" + evidence()) }
    private fun assertFalse(cond: Boolean) { if (cond) fail("assertFalse failed" + evidence()) }
    private fun assertEquals(expected: Any?, actual: Any?) { if (expected != actual) fail("expected:<$expected> but was:<$actual>" + evidence()) }
    private fun assertEquals(message: String, expected: Any?, actual: Any?) { if (expected != actual) fail("$message expected:<$expected> but was:<$actual>" + evidence()) }

    /** A return to the app: the follower wakes (a backoff ends early) and the chat checks for news. */
    private fun back(vm: ChatViewModel) = vm.resumed()

    /**
     * The owner comes back once, after the follower's poll number [n] has failed: that ends its backoff, so the next poll runs at once
     * (the backoff's wait is on the test dispatcher's clock and never runs out by itself, so only a return ends it).
     *
     * A return that comes before the follower waits is lost, so the test waits for what it can see: the HTTP client has no call left
     * in flight. The follower takes a failed answer on the callback's own thread (Main is the unconfined test dispatcher) and runs on to
     * its wait before the client counts that call as finished, so with no call in flight the follower is waiting and the return reaches
     * it. No pause, no guess about how long that takes.
     */
    private fun backAfterPoll(vm: ChatViewModel, n: Int) {
        until("poll $n was made") { polls.get() >= n }
        backWhenIdle(vm)
    }

    /** A return once no call is in flight (see [backAfterPoll]): the follower waits, so the return reaches it. */
    private fun backWhenIdle(vm: ChatViewModel) {
        until("no call in flight: the follower waits") { client.dispatcher.runningCallsCount() == 0 && client.dispatcher.queuedCallsCount() == 0 }
        back(vm)
    }

    private fun lookups() = synchronized(requests) { requests.count { it.method == "GET" && it.path.orEmpty().startsWith("/api/messages/by-client-id/") } }

    private fun posts() = synchronized(requests) { requests.count { it.method == "POST" && it.path == "/api/turns" } }

    /**
     * How many different sends the app made: a POST replayed by the HTTP client carries the same client_message_id, which the server
     * answers "again" to, so the sends are counted by their ids. With every request when it is not [n].
     */
    private fun sendCount(): Int = synchronized(postBodies) { postBodies.map { clientIdOf(it) }.distinct().size }

    private fun assertPosts(n: Int) {
        val sends = sendCount()
        assertTrue("sends $sends, want $n; posts ${posts()}", sends == n)
    }

    private fun errors(vm: ChatViewModel) = vm.state.value.items.filterIsInstance<ChatItem.Error>()

    private val done = { MockResponse().setBody("""{"events":[],"next":0,"done":true}""") }
    private val notStored = """{"stored":false,"pending":false,"message_id":null,"turn_id":"","state":""}"""
    private fun stored(turn: String, state: String) = """{"stored":true,"pending":false,"message_id":7,"turn_id":"$turn","state":"$state"}"""
    private val mid = """[{"id":7,"role":"user","content":"안녕"}]"""
    private fun clientIdOf(body: String): String = Regex("\"client_message_id\":\"([^\"]+)\"").find(body)?.groupValues?.get(1).orEmpty()
    private fun sendHello(vm: ChatViewModel) { vm.setInput("안녕"); vm.send() }

    @Test fun aReturnChecksForNewsAtOnceWhenIdle() {
        val vm = vm()
        vm.reload()
        until("newest page") { vm.state.value.loaded }
        val from = synchronized(requests) { requests.size }
        back(vm)
        until("news check") { synchronized(requests) { requests.drop(from).any { it.path == "/api/messages?limit=1" } } }
    }

    @Test fun theLineShowsOnlyOnScreenAfterItWasDownAWhileAndNeverAsARow() {
        val vm = vm()
        vm.setInput("안녕")
        vm.send()
        until("the reply runs") { vm.state.value.busy && polls.get() >= 1 }
        // the follower asks again only after its first failed poll has marked the line down (LineWatch.down); the clock moves
        // after that, so no tick can see the line up at 15 s and every later tick counts the time
        backAfterPoll(vm, 1)   // the backoff runs on the test clock: the owner's return ends it
        until("the line is marked down") { polls.get() >= 2 }
        platform.now = 15_000
        backAfterPoll(vm, 2)
        until("the line shows") { vm.state.value.reconnecting }
        platform.on = false
        backWhenIdle(vm)
        until("hidden: nothing shows") { !vm.state.value.reconnecting }
        platform.on = true
        poll = { done() }
        backWhenIdle(vm)
        until("the reply ends") { !vm.state.value.busy }
        assertFalse(vm.state.value.reconnecting)
        assertTrue("no error row after a line trouble", errors(vm).isEmpty())
        assertTrue("no notice row", vm.state.value.items.none { it is ChatItem.Notice })
        assertPosts(1)   // the message was sent once
    }

    @Test fun aLongSeriesOfFailuresEndsWithTheReplyNotAnError() {
        val vm = vm()
        vm.setInput("안녕")
        vm.send()
        for (n in 1..4) backAfterPoll(vm, n)   // the owner comes back after each failed poll
        until("several failed polls") { polls.get() >= 5 }
        poll = { done() }
        backWhenIdle(vm)
        until("the reply ends") { !vm.state.value.busy }
        assertTrue("no error row", errors(vm).isEmpty())
    }

    @Test fun aSendThatNeverReachedTheServerShowsTheNetworkErrorWhenNothingIsStored() {
        postTurn = { MockResponse().setSocketPolicy(SocketPolicy.DISCONNECT_AFTER_REQUEST) }
        val vm = vm()
        vm.setInput("안녕")
        vm.send()
        // the row comes first and the reply's end (busy off) right after it: wait for both, not for the row alone
        until("the error row, and the reply ended") { errors(vm).isNotEmpty() && !vm.state.value.busy }
        assertTrue("requests: " + synchronized(requests) { requests.map { it.method + " " + it.path } }, errors(vm).single().error is ChatError.NotSent)
        assertFalse(vm.state.value.busy)
    }

    @Test fun aSendThatReachedTheServerIsFollowedAndNotSentAgain() {
        postTurn = { MockResponse().setSocketPolicy(SocketPolicy.DISCONNECT_AFTER_REQUEST) }
        lookup = { MockResponse().setBody(stored("t1", "running")) }
        status = """{"busy":true,"running":[{"turn_id":"t1","source":"chat"}]}"""
        poll = { done() }
        val vm = vm()
        vm.setInput("안녕")
        vm.send()
        until("the reply ends") { !vm.state.value.busy && polls.get() >= 1 }
        assertTrue("no error row", errors(vm).isEmpty())
        assertTrue("sent at most once", sendCount() <= 1)
    }

    @Test fun aReplyThatEndedWhileAwayLoadsWithoutAnError() {
        poll = { n ->
            when (n) {
                1 -> MockResponse().setBody("""{"events":[],"next":1,"done":false}""")
                2 -> MockResponse().setResponseCode(503).setBody("""{"detail":"down"}""")
                else -> MockResponse().setResponseCode(404).setBody("""{"detail":"gone"}""")   // finished and kept, then the window ended
            }
        }
        val vm = vm()
        vm.setInput("안녕")
        vm.send()
        backAfterPoll(vm, 2)   // the owner comes back after the failed poll
        until("the reply is over") { polls.get() >= 3 && !vm.state.value.busy }
        assertTrue("no error row", errors(vm).isEmpty())
    }

    @Test fun openingAMessageWhileAReplyRunsWaitsForItsEnd() {
        val vm = vm()
        vm.setInput("안녕")
        vm.send()
        until("the reply runs") { vm.state.value.busy && polls.get() >= 1 }
        var found: OpenAt? = null
        vm.openAt(31L) { found = it }
        until("answer") { found != null }
        assertEquals(OpenAt.Later, found)
    }

    @Test fun aKeptReplyIsPickedUpOnReturnOnlyWhileTheServerRunsIt() {
        val s = sessions()
        s.keep(Caches.FOLLOWING, "t1")
        status = """{"busy":true,"running":[{"turn_id":"t1","source":"chat"}]}"""
        poll = { done() }
        val vm = vm(s)
        back(vm)
        until("picked up") { polls.get() >= 1 }
        until("the reply ends") { !vm.state.value.busy }
        assertPosts(0)   // followed, never sent
        assertEquals("", s.cached(Caches.FOLLOWING))
    }

    @Test fun aKeptReplyThatEndedIsForgottenAndNotReplayed() {
        val s = sessions()
        s.keep(Caches.FOLLOWING, "t1")
        status = """{"busy":false,"running":[]}"""
        val vm = vm(s)
        back(vm)
        until("forgotten") { s.cached(Caches.FOLLOWING) == "" }
        assertEquals(0, polls.get())
        assertFalse(vm.state.value.busy)
    }

    // ---- A1 and A2: a message the server may have stored is never sent twice; asking first, on every case

    private fun notSentKey(vm: ChatViewModel): String = errors(vm).single { it.error is ChatError.NotSent }.key

    @Test fun everySendCarriesItsOwnClientMessageId() {
        poll = { done() }
        val vm = vm()
        sendHello(vm)
        until("the reply ends") { !vm.state.value.busy }
        vm.setInput("또")
        vm.send()
        until("the second reply ends") { sendCount() == 2 && !vm.state.value.busy }
        val ids = postBodies.map { clientIdOf(it) }
        assertEquals(2, ids.size)
        assertTrue(ids[0].length >= 8)
        assertTrue(ids[0] != ids[1])
    }

    @Test fun aLostPostThatIsStoredAndRunningIsFollowedWithoutARow() {
        postTurn = { MockResponse().setSocketPolicy(SocketPolicy.DISCONNECT_AFTER_REQUEST) }
        lookup = { MockResponse().setBody(stored("t1", "running")) }
        poll = { done() }
        val vm = vm()
        sendHello(vm)
        until("the reply ends") { !vm.state.value.busy && polls.get() >= 1 }
        assertTrue(errors(vm).isEmpty())
        assertPosts(1)
    }

    @Test fun aLostPostThatIsStoredAndDoneLoadsWithoutARow() {
        postTurn = { MockResponse().setSocketPolicy(SocketPolicy.DISCONNECT_AFTER_REQUEST) }
        lookup = { MockResponse().setBody(stored("", "done")) }
        val vm = vm()
        sendHello(vm)
        until("idle") { !vm.state.value.busy }
        assertTrue(errors(vm).isEmpty())
        assertPosts(1)
    }

    @Test fun aLostPostNotStoredWithNothingRunningOffersAResendWithTheSameId() {
        var n = 0
        postTurn = { if (n++ == 0) MockResponse().setSocketPolicy(SocketPolicy.DISCONNECT_AFTER_REQUEST) else MockResponse().setBody("""{"id":"t1"}""") }
        poll = { done() }
        val vm = vm()
        sendHello(vm)
        until("the resend is offered") { !vm.state.value.busy && errors(vm).any { it.error is ChatError.NotSent } }
        assertPosts(1)
        vm.retry(notSentKey(vm))
        until("the resent reply ends") { posts() == 2 && !vm.state.value.busy }   // the same id twice: one message on the server
        val ids = postBodies.map { clientIdOf(it) }
        assertEquals(ids[0], ids[1])   // the same id: the server keeps one message
        assertTrue(ids[0].isNotEmpty())
    }

    @Test fun aLostPostNotStoredWhileAChatReplyRunsFollowsItAndIsNotSentAgain() {
        postTurn = { MockResponse().setSocketPolicy(SocketPolicy.DISCONNECT_AFTER_REQUEST) }
        status = """{"busy":true,"running":[{"turn_id":"t1","source":"chat"}]}"""
        poll = { status = """{"busy":false,"running":[]}"""; done() }
        val vm = vm()
        sendHello(vm)
        until("the follow ends and the check finds nothing stored") { !vm.state.value.busy && errors(vm).isNotEmpty() }
        assertTrue(errors(vm).single().error is ChatError.NotSent)
        assertPosts(1)
    }

    @Test fun aLostPostWhoseLookupFailsShowsTheMaybeSentRowWithoutARetry() {
        postTurn = { MockResponse().setSocketPolicy(SocketPolicy.DISCONNECT_AFTER_REQUEST) }
        lookup = { MockResponse().setResponseCode(500).setBody("""{"detail":"x"}""") }
        val vm = vm()
        sendHello(vm)
        until("the maybe-sent row") { errors(vm).any { it.error is ChatError.MaybeSent } }
        assertPosts(1)
        val key = errors(vm).single().key
        assertEquals(null, MessageActions.retryText(vm.state.value.items, key))
        vm.retry(key)   // nothing happens: no second send
        assertPosts(1)
    }

    @Test fun aPendingLookupIsMaybeSentToo() {
        postTurn = { MockResponse().setSocketPolicy(SocketPolicy.DISCONNECT_AFTER_REQUEST) }
        lookup = { MockResponse().setBody("""{"stored":false,"pending":true,"message_id":null,"turn_id":"","state":""}""") }
        val vm = vm()
        sendHello(vm)
        until("the maybe-sent row") { errors(vm).any { it.error is ChatError.MaybeSent } }
        assertPosts(1)
    }

    @Test fun anOldServerWithTheTextAfterTheSendAndNothingRunningLoadsWithoutARow() {
        postTurn = { MockResponse().setSocketPolicy(SocketPolicy.DISCONNECT_AFTER_REQUEST) }
        lookup = { MockResponse().setResponseCode(404).setBody("""{"detail":"no"}""") }
        page = mid
        val vm = vm()
        sendHello(vm)
        until("idle") { !vm.state.value.busy && polls.get() >= 0 && posts() == 1 }
        assertTrue(errors(vm).isEmpty())
    }

    @Test fun anOldServerWithTheTextAndAReplyRunningIsFollowed() {
        postTurn = { MockResponse().setSocketPolicy(SocketPolicy.DISCONNECT_AFTER_REQUEST) }
        lookup = { MockResponse().setResponseCode(404).setBody("""{"detail":"no"}""") }
        page = mid
        status = """{"busy":true,"running":[{"turn_id":"t1","source":"chat"}]}"""
        poll = { done() }
        val vm = vm()
        sendHello(vm)
        until("the reply ends") { !vm.state.value.busy && polls.get() >= 1 }
        assertTrue(errors(vm).isEmpty())
        assertPosts(1)
    }

    @Test fun anOldServerWithoutTheTextIsNotSent() {
        postTurn = { MockResponse().setSocketPolicy(SocketPolicy.DISCONNECT_AFTER_REQUEST) }
        lookup = { MockResponse().setResponseCode(404).setBody("""{"detail":"no"}""") }
        page = "[]"
        val vm = vm()
        sendHello(vm)
        until("the resend is offered") { !vm.state.value.busy && errors(vm).any { it.error is ChatError.NotSent } }
    }

    @Test fun anOldServerWhoseMessagesCannotBeReadIsMaybeSent() {
        postTurn = { MockResponse().setSocketPolicy(SocketPolicy.DISCONNECT_AFTER_REQUEST) }
        lookup = { MockResponse().setResponseCode(404).setBody("""{"detail":"no"}""") }
        page = "[]"
        val vm = vm()
        sendHello(vm)
        until("the row") { errors(vm).isNotEmpty() }
    }

    @Test fun aPostAnsweredAgainWithAnEmptyIdLoadsWithoutFollowingOrARow() {
        postTurn = { MockResponse().setBody("""{"id":"","again":true}""") }
        val vm = vm()
        sendHello(vm)
        until("idle") { !vm.state.value.busy && posts() == 1 }
        assertEquals(0, polls.get())
        assertTrue(errors(vm).isEmpty())
    }

    @Test fun aPostAnsweredAgainWithARunningTurnIsFollowed() {
        postTurn = { MockResponse().setBody("""{"id":"t1","again":true}""") }
        poll = { done() }
        val vm = vm()
        sendHello(vm)
        until("the reply ends") { !vm.state.value.busy && polls.get() >= 1 }
        assertPosts(1)
        assertTrue(errors(vm).isEmpty())
    }

    @Test fun aRetryOfAFailedSendKeepsItsIdAndAsksTheServerFirst() {
        var n = 0
        postTurn = { if (n++ == 0) MockResponse().setResponseCode(502).setBody("""{"detail":"bad gateway"}""") else MockResponse().setBody("""{"id":"t1"}""") }
        poll = { done() }
        val vm = vm()
        sendHello(vm)
        until("the resend is offered") { !vm.state.value.busy && errors(vm).any { it.error is ChatError.NotSent } }
        vm.retry(notSentKey(vm))
        until("the second reply ends") { posts() == 2 && !vm.state.value.busy }
        val ids = postBodies.map { clientIdOf(it) }
        assertEquals("the same id: the server keeps one message", ids[0], ids[1])
    }

    // ---- Revision 2: every failed send keeps its id and is looked up first; a delivered send leaves no red row

    @Test fun aServerErrorAfterTheStoreIsFollowedAndNotSentAgain() {
        postTurn = { MockResponse().setResponseCode(500).setBody("""{"detail":"boom"}""") }
        lookup = { MockResponse().setBody(stored("t1", "running")) }
        status = """{"busy":true,"running":[{"turn_id":"t1","source":"chat"}]}"""
        poll = { done() }
        val vm = vm()
        sendHello(vm)
        until("the reply ends") { !vm.state.value.busy && polls.get() >= 1 }
        assertTrue("no error row: " + errors(vm), errors(vm).isEmpty())
        assertPosts(1)
    }

    @Test fun aFailedSendWhoseLookupFailsIsMaybeSentAndNeverRetried() {
        postTurn = { MockResponse().setResponseCode(504) }
        lookup = { MockResponse().setResponseCode(500) }
        val vm = vm()
        sendHello(vm)
        until("the maybe-sent row") { errors(vm).any { it.error is ChatError.MaybeSent } }
        val key = errors(vm).single().key
        assertEquals(null, MessageActions.retryText(vm.state.value.items, key))
        vm.retry(key)
        assertPosts(1)
    }

    @Test fun aRetryAfterADeliveredResendLeavesNoRedRow() {
        var n = 0
        postTurn = { if (n++ == 0) MockResponse().setSocketPolicy(SocketPolicy.DISCONNECT_AFTER_REQUEST) else MockResponse().setBody("""{"id":"t1"}""") }
        poll = { done() }
        val vm = vm()
        sendHello(vm)
        until("the resend is offered") { !vm.state.value.busy && errors(vm).any { it.error is ChatError.NotSent } }
        vm.retry(notSentKey(vm))
        until("the resent reply ends") { posts() == 2 && !vm.state.value.busy }
        assertTrue("no red row once delivered: " + errors(vm), errors(vm).isEmpty())
    }

    @Test fun aNotSentRowGoesWhenTheHistoryShowsTheMessage() {
        postTurn = { MockResponse().setSocketPolicy(SocketPolicy.DISCONNECT_AFTER_REQUEST) }
        val vm = vm()
        sendHello(vm)
        until("the resend is offered") { !vm.state.value.busy && errors(vm).any { it.error is ChatError.NotSent } }
        page = """[{"id":8,"role":"user","content":"안녕","client_message_id":"${clientIdOf(postBodies[0])}"}]"""
        vm.reload()
        until("the row goes") { errors(vm).none { it.error is ChatError.NotSent } }
    }

    // ---- Revision 3 (F3): a row is cleared by the client id the server returns for the owner's own message, never by its text

    @Test fun aSecondSendWithTheSameTextStaysRedWhenOnlyTheFirstIsDelivered() {
        var n = 0
        postTurn = { if (n++ == 0) MockResponse().setBody("""{"id":"t1"}""") else MockResponse().setSocketPolicy(SocketPolicy.DISCONNECT_AFTER_REQUEST) }
        poll = { done() }
        val vm = vm()
        vm.send(given = "ok")
        until("the first reply ends") { !vm.state.value.busy && posts() == 1 }
        vm.send(given = "ok")
        back(vm)   // the owner comes back once: the second send's failed POST is checked; the wait records what it showed
        until("the second is not sent") { !vm.state.value.busy && errors(vm).any { it.error is ChatError.NotSent } }
        // the history has the first "ok" (its client id), not the second: the second row must stay
        page = """[{"id":8,"role":"user","content":"ok","client_message_id":"${clientIdOf(postBodies[0])}"}]"""
        vm.reload()
        until("the history is on screen") { vm.state.value.items.any { it is ChatItem.Msg && it.id == 8L } }
        assertEquals(1, errors(vm).count { it.error is ChatError.NotSent })
    }

    @Test fun aReloadWhoseMessageCarriesTheRowsClientIdClearsIt() {
        var n = 0
        postTurn = { if (n++ == 0) MockResponse().setBody("""{"id":"t1"}""") else MockResponse().setSocketPolicy(SocketPolicy.DISCONNECT_AFTER_REQUEST) }
        poll = { done() }
        val vm = vm()
        vm.send(given = "ok")
        until("the first reply ends") { !vm.state.value.busy && posts() == 1 }
        vm.send(given = "ok")
        back(vm)   // the owner comes back once: the second send's failed POST is checked; the wait records what it showed
        until("the second is not sent") { !vm.state.value.busy && errors(vm).any { it.error is ChatError.NotSent } }
        page = """[{"id":8,"role":"user","content":"ok","client_message_id":"${clientIdOf(postBodies[1])}"}]"""
        vm.reload()
        until("the row goes") { errors(vm).none { it.error is ChatError.NotSent } }
    }

    @Test fun aRetryKeepsTheAnswersOfTheFirstSend() {
        var n = 0
        postTurn = { if (n++ == 0) MockResponse().setSocketPolicy(SocketPolicy.DISCONNECT_AFTER_REQUEST) else MockResponse().setBody("""{"id":"t1"}""") }
        poll = { done() }
        val vm = vm()
        vm.send(given = "안녕", answers = listOf(ReplyAnswer(1, "예")))
        until("the resend is offered") { !vm.state.value.busy && errors(vm).any { it.error is ChatError.NotSent } }
        vm.retry(notSentKey(vm))
        until("the second reply ends") { posts() == 2 && !vm.state.value.busy }
        assertTrue("the second send carries the answers: " + postBodies[1], postBodies[1].contains("\"answers\"") && postBodies[1].contains("예"))
    }

    @Test fun aRefusedSendShowsTheServersWordsAndARetryReusesTheSameId() {
        var n = 0
        postTurn = { if (n++ == 0) MockResponse().setResponseCode(422).setBody("""{"detail":"bad"}""") else MockResponse().setBody("""{"id":"t1"}""") }
        poll = { done() }
        val vm = vm()
        sendHello(vm)
        until("the server's words") { errors(vm).any { it.error is ChatError.Message } }
        assertEquals(0, lookups())
        vm.retry(errors(vm).single().key)
        until("the second reply ends") { posts() == 2 && !vm.state.value.busy }
        val ids = postBodies.map { clientIdOf(it) }
        assertEquals(ids[0], ids[1])
    }

    @Test fun aBadRequestShowsTheServersWordsAndMakesNoLookup() {
        postTurn = { MockResponse().setResponseCode(400).setBody("""{"detail":"that file is too big"}""") }
        val vm = vm()
        sendHello(vm)
        until("the server's words") { errors(vm).any { it.error is ChatError.Message } }
        assertEquals("that file is too big", (errors(vm).single().error as ChatError.Message).text)
        assertEquals(0, lookups())
        assertPosts(1)
    }

    @Test fun aRetryOfABadRequestRowSendsWithTheSameClientId() {
        var n = 0
        postTurn = { if (n++ == 0) MockResponse().setResponseCode(400).setBody("""{"detail":"that file is too big"}""") else MockResponse().setBody("""{"id":"t1"}""") }
        poll = { done() }
        val vm = vm()
        sendHello(vm)
        until("the server's words") { errors(vm).any { it.error is ChatError.Message } }
        vm.retry(errors(vm).single().key)
        until("the second reply ends") { posts() == 2 && !vm.state.value.busy }
        val ids = postBodies.map { clientIdOf(it) }
        assertTrue(ids[0].isNotEmpty())
        assertEquals("a retry never makes a new id", ids[0], ids[1])
    }

    @Test fun aBadGatewayGoesThroughTheLookup() {
        postTurn = { MockResponse().setResponseCode(502).setBody("""{"detail":"bad gateway"}""") }
        lookup = { MockResponse().setBody(stored("t1", "running")) }
        status = """{"busy":true,"running":[{"turn_id":"t1","source":"chat"}]}"""
        poll = { done() }
        val vm = vm()
        sendHello(vm)
        until("the reply ends") { !vm.state.value.busy && polls.get() >= 1 }
        assertTrue("asked the server first", lookups() >= 1)
        assertTrue("no error row: " + errors(vm), errors(vm).isEmpty())
        assertPosts(1)
    }

    // ---- Revision 4 (G1): a message stored with no turn started is repeated once with the same id; if that fails too, a row says so

    private val storedNotStarted = """{"stored":true,"pending":false,"message_id":7,"turn_id":"","started":false,"state":"not_started"}"""

    @Test fun aStoredMessageWithNoTurnStartedIsRepeatedOnceWithTheSameId() {
        var n = 0
        postTurn = { if (n++ == 0) MockResponse().setSocketPolicy(SocketPolicy.DISCONNECT_AFTER_REQUEST) else { accepted(); MockResponse().setBody("""{"id":"t1"}""") } }
        lookup = { MockResponse().setBody(storedNotStarted) }
        poll = { done() }
        val vm = vm()
        sendHello(vm)
        until("the repeat's reply is followed to its end") { !vm.state.value.busy && polls.get() >= 1 }
        assertEquals("the app sent it again by itself", 2, posts())
        val ids = postBodies.map { clientIdOf(it) }
        assertEquals(ids[0], ids[1])
        assertTrue("no error row: " + errors(vm), errors(vm).isEmpty())
    }

    @Test fun aRepeatThatFailsTooShowsAStoredMessageRowWithASameIdRetry() {
        var n = 0
        postTurn = { when (n++) {
            0 -> MockResponse().setSocketPolicy(SocketPolicy.DISCONNECT_AFTER_REQUEST)
            1 -> MockResponse().setResponseCode(500).setBody("""{"detail":"boom"}""")
            else -> { accepted(); MockResponse().setBody("""{"id":"t1"}""") }
        } }
        lookup = { MockResponse().setBody(storedNotStarted) }
        poll = { done() }
        val vm = vm()
        sendHello(vm)
        until("the row says the answer could not start") { errors(vm).any { it.error is ChatError.StoredNoReply } }
        vm.retry(errors(vm).single().key)
        until("the retried reply ends") { posts() == 3 && !vm.state.value.busy }
        val ids = postBodies.map { clientIdOf(it) }
        assertEquals("every try carries the same id", 1, ids.distinct().size)
        assertTrue("the row goes once the answer starts", errors(vm).none { it.error is ChatError.StoredNoReply })
    }

    /** The owner's bubbles with the words sent (a repeat or a retry adds none: the first one stays on screen). */
    private fun bubbles(vm: ChatViewModel) = vm.state.value.items.count { it is ChatItem.Msg && it.mine && it.text == "안녕" }

    @Test fun aRepeatAddsNoBubble() {
        var n = 0
        postTurn = { if (n++ == 0) MockResponse().setSocketPolicy(SocketPolicy.DISCONNECT_AFTER_REQUEST) else { accepted(); MockResponse().setBody("""{"id":"t1"}""") } }
        lookup = { MockResponse().setBody(storedNotStarted) }
        poll = { done() }
        val vm = vm()
        sendHello(vm)
        until("the repeat's reply is followed to its end") { !vm.state.value.busy && polls.get() >= 1 }
        assertEquals("the app sent it again by itself", 2, posts())
        assertEquals("one bubble for the one message: " + vm.state.value.items, 1, bubbles(vm))
    }

    @Test fun aRetryFromTheRowAddsNoBubble() {
        var n = 0
        postTurn = { when (n++) {
            0 -> MockResponse().setSocketPolicy(SocketPolicy.DISCONNECT_AFTER_REQUEST)
            1 -> MockResponse().setResponseCode(500).setBody("""{"detail":"boom"}""")
            else -> { accepted(); MockResponse().setBody("""{"id":"t1"}""") }
        } }
        lookup = { MockResponse().setBody(storedNotStarted) }
        poll = { done() }
        val vm = vm()
        sendHello(vm)
        until("the row says the answer could not start") { errors(vm).any { it.error is ChatError.StoredNoReply } }
        assertEquals("the failed repeat added no bubble: " + vm.state.value.items, 1, bubbles(vm))
        vm.retry(errors(vm).single().key)
        until("the retried reply ends") { posts() == 3 && !vm.state.value.busy }
        assertEquals("a retry from the row adds no bubble: " + vm.state.value.items, 1, bubbles(vm))
        assertTrue("the row goes once the answer starts", errors(vm).none { it.error is ChatError.StoredNoReply })
    }

    /** R6-M1: the stored message's repeat fails on the network (MaybeSent), the owner comes back and the check finds no turn again: the
     * row says the answer did not start and its 다시 시도 still sends the same id (no silent drop, no relaunch needed). */
    @Test fun aRepeatThatFailsOnTheNetworkKeepsItsRetryWhenTheOwnerComesBack() {
        var n = 0
        postTurn = { when (n++) {
            0, 1 -> MockResponse().setSocketPolicy(SocketPolicy.DISCONNECT_AFTER_REQUEST)   // the send, then its repeat: no answer
            else -> { accepted(); MockResponse().setBody("""{"id":"t1"}""") }
        } }
        var l = 0
        lookup = { _ -> when (l++) {
            0 -> MockResponse().setBody(storedNotStarted)   // the send: stored, no turn: the app repeats it once
            1 -> MockResponse().setResponseCode(500).setBody("""{"detail":"boom"}""")   // the repeat's check cannot be had: maybe sent
            else -> MockResponse().setBody(storedNotStarted)   // back on screen: still no turn
        } }
        poll = { done() }
        val vm = vm()
        sendHello(vm)
        // MaybeSent is shown by the failed repeat's check, with no return needed: the wait records what it showed
        val seen = until("the row says the send may have arrived") { errors(vm).any { it.error is ChatError.MaybeSent } }
        assertTrue("MaybeSent was shown: $seen", seen.any { it.contains("MaybeSent") })
        back(vm)   // the owner comes back: the check of the row finds the stored message with no turn
        until("the row says the answer could not start") { errors(vm).any { it.error is ChatError.StoredNoReply } }
        assertEquals("one row for the send: " + errors(vm), 1, errors(vm).size)
        vm.retry(errors(vm).single().key)
        until("the retried reply ends") { posts() == 3 && !vm.state.value.busy }
        assertTrue("the row goes once the answer starts", errors(vm).none { it.error is ChatError.StoredNoReply })
        assertEquals("every try carries the same id", 1, postBodies.map { clientIdOf(it) }.distinct().size)
    }

    /** R6-2: a 4xx answer keeps the bubble with its row; the 다시 시도 of the row adds no second bubble. */
    @Test fun aRetryOfARefusedMessageAddsNoBubble() {
        var n = 0
        postTurn = { if (n++ == 0) MockResponse().setResponseCode(400).setBody("""{"detail":"refused"}""") else MockResponse().setBody("""{"id":"t1"}""") }
        poll = { done() }
        val vm = vm()
        sendHello(vm)
        until("the refusal row") { errors(vm).any { it.error is ChatError.Message } }
        assertEquals("the refused send shows one bubble", 1, bubbles(vm))
        poll = { _ -> MockResponse().setBody("""{"events":[],"next":0,"done":false}""") }   // holds until the bubble is counted
        vm.retry(errors(vm).single().key)
        until("the retried send is posted") { posts() == 2 }
        assertEquals("a retry of a refused send adds no bubble: " + vm.state.value.items, 1, bubbles(vm))
        poll = { _ -> done() }
        until("the retried reply ends") { !vm.state.value.busy }
    }

    /** R6-2: a send that did not reach the server (NotSent) keeps its bubble; its 다시 시도 adds no second bubble. */
    @Test fun aRetryOfANotSentMessageAddsNoBubble() {
        var n = 0
        postTurn = { if (n++ == 0) MockResponse().setSocketPolicy(SocketPolicy.DISCONNECT_AFTER_REQUEST) else MockResponse().setBody("""{"id":"t1"}""") }
        poll = { done() }
        val vm = vm()
        sendHello(vm)
        until("the resend is offered") { !vm.state.value.busy && errors(vm).any { it.error is ChatError.NotSent } }
        assertEquals("the lost send shows one bubble", 1, bubbles(vm))
        poll = { _ -> MockResponse().setBody("""{"events":[],"next":0,"done":false}""") }   // holds until the bubble is counted
        vm.retry(notSentKey(vm))
        until("the retried send is posted") { posts() == 2 }
        assertEquals("a retry of a not-sent message adds no bubble: " + vm.state.value.items, 1, bubbles(vm))
        poll = { _ -> done() }
        until("the retried reply ends") { !vm.state.value.busy }
    }

    /**
     * A reload that is waiting for the server's views while the owner sends: the send's bubble stays. The latches hold the views
     * answer until the send has started, then let it go; the reload is run to its end on a thread of its own (no sleep, no timeout).
     */
    @Test fun aSendStartedWhileAReloadWaitsForTheViewsKeepsItsBubble() {
        val hold = java.util.concurrent.CountDownLatch(1).also { viewsHold = it }
        poll = { _ -> MockResponse().setBody("""{"events":[],"next":0,"done":false}""") }   // the reply keeps running
        val vm = vm()
        val reload = Thread { kotlinx.coroutines.runBlocking { vm.history.reloadNow() } }.also { it.start() }
        try {
            viewsArrived.await()   // the reload has the messages and waits for the views
            sendHello(vm)
            assertTrue("the send is on its way", vm.state.value.busy)
            assertEquals("the send shows its bubble", 1, bubbles(vm))
        } finally {
            hold.countDown()
            reload.join()
        }
        assertEquals("the reload ended and the sent bubble is still there: " + vm.state.value.items, 1, bubbles(vm))
    }

    /** The same for a search hit that is being opened: its window must not replace the list under a send that started meanwhile. */
    @Test fun aSendStartedWhileASearchHitIsFetchedKeepsItsBubble() {
        val hold = java.util.concurrent.CountDownLatch(1).also { aroundHold = it }
        poll = { _ -> MockResponse().setBody("""{"events":[],"next":0,"done":false}""") }
        val vm = vm()
        val answered = java.util.concurrent.CountDownLatch(1)
        var found: OpenAt? = null
        vm.openAt(31L) { found = it; answered.countDown() }
        try {
            aroundArrived.await()   // the window is being fetched
            sendHello(vm)
            assertEquals("the send shows its bubble", 1, bubbles(vm))
        } finally {
            hold.countDown()
        }
        answered.await()
        assertEquals("the hit waits for the reply's end", OpenAt.Later, found)
        assertEquals("the sent bubble is still there: " + vm.state.value.items, 1, bubbles(vm))
    }

    // ---- the low items of Revision 4 (Kotlin)

    @Test fun aCancelledSendForgetsItsPendingEntry() {
        val s = sessions()
        val vm = vm(s)
        postTurn = { MockResponse().setBody("""{"id":"t1"}""") }
        poll = { MockResponse().setBodyDelay(2, java.util.concurrent.TimeUnit.SECONDS).setBody("""{"events":[],"next":0,"done":false}""") }
        vm.send(given = "안녕")
        until("the reply runs") { vm.state.value.busy && polls.get() >= 1 }
        assertTrue("kept while it runs", s.cached(Caches.PENDING).orEmpty().isNotEmpty())
        vm.stop()
        until("the owner's stop forgets it") { s.cached(Caches.PENDING).orEmpty().isEmpty() }
    }

    @Test fun clearingTheHistoryForgetsThePendingSends() {
        val s = sessions()
        val vm = vm(s)
        postTurn = { MockResponse().setSocketPolicy(SocketPolicy.DISCONNECT_AFTER_REQUEST) }
        vm.send(given = "안녕")
        until("the resend is offered") { !vm.state.value.busy && errors(vm).any { it.error is ChatError.NotSent } }
        assertTrue(s.cached(Caches.PENDING).orEmpty().isNotEmpty())
        s.historyWasCleared()
        until("nothing is pending") { s.cached(Caches.PENDING).orEmpty().isEmpty() }
    }

    @Test fun twoRetriesTappedTogetherBothSendTheirOwnMessage() {
        var n = 0
        postTurn = { if (n++ < 2) MockResponse().setSocketPolicy(SocketPolicy.DISCONNECT_AFTER_REQUEST) else MockResponse().setBody("""{"id":"t1"}""") }
        poll = { done() }
        val vm = vm()
        vm.send(given = "첫째")
        until("first offered") { !vm.state.value.busy && errors(vm).size == 1 }
        vm.send(given = "둘째")
        until("second offered") { !vm.state.value.busy && errors(vm).size == 2 }
        val rows = errors(vm).map { it.key }
        vm.retry(rows[0])
        vm.retry(rows[1])
        until("both retried replies end") { posts() == 4 && !vm.state.value.busy }
        assertTrue("no row left: " + errors(vm), errors(vm).isEmpty())
    }

    @Test fun aStorageFullAnswerIsLookedUpLikeAnyServerError() {
        postTurn = { MockResponse().setResponseCode(507).setBody("""{"detail":"full","code":"disk_full"}""") }
        val vm = vm()
        sendHello(vm)
        until("the resend is offered") { !vm.state.value.busy && errors(vm).any { it.error is ChatError.NotSent } }
        assertTrue("asked the server first", lookups() >= 1)
    }

    @Test fun aSendWaitingWhenTheAppWasKilledIsCheckedOnTheNextStart() {
        postTurn = { MockResponse().setSocketPolicy(SocketPolicy.DISCONNECT_AFTER_REQUEST) }
        val s = sessions()
        val first = vm(s)
        sendHello(first)
        until("the resend is offered") { !first.state.value.busy && errors(first).any { it.error is ChatError.NotSent } }
        // the app is killed and started again: the new process has only what was kept, and asks the server first
        val second = vm(s)
        back(second)   // the new start comes to the screen once
        until("the send is checked and offered again") { errors(second).any { it.error is ChatError.NotSent } }
        assertPosts(1)
    }

    @Test fun aMaybeSentRowBecomesStoredOnReturn() {
        postTurn = { MockResponse().setSocketPolicy(SocketPolicy.DISCONNECT_AFTER_REQUEST) }
        lookup = { MockResponse().setResponseCode(500) }
        val vm = vm()
        sendHello(vm)
        until("the maybe-sent row") { errors(vm).any { it.error is ChatError.MaybeSent } }
        lookup = { MockResponse().setBody(stored("", "done")) }
        back(vm)
        until("the row goes") { errors(vm).none { it.error is ChatError.MaybeSent } }
        assertPosts(1)
    }

    @Test fun aMaybeSentRowBecomesNotSentOnReturnWhenNothingIsStored() {
        postTurn = { MockResponse().setSocketPolicy(SocketPolicy.DISCONNECT_AFTER_REQUEST) }
        lookup = { MockResponse().setResponseCode(500) }
        val vm = vm()
        sendHello(vm)
        until("the maybe-sent row") { errors(vm).any { it.error is ChatError.MaybeSent } }
        lookup = { MockResponse().setBody(notStored) }
        back(vm)
        until("the resend is offered") { !vm.state.value.busy && errors(vm).any { it.error is ChatError.NotSent } }
    }

    @Test fun aRetryWhileAChatReplyRunsFollowsItAndPostsNothing() {
        postTurn = { MockResponse().setSocketPolicy(SocketPolicy.DISCONNECT_AFTER_REQUEST) }
        val vm = vm()
        sendHello(vm)
        until("the resend is offered") { !vm.state.value.busy && errors(vm).any { it.error is ChatError.NotSent } }
        status = """{"busy":true,"running":[{"turn_id":"t1","source":"chat"}]}"""
        poll = { status = """{"busy":false,"running":[]}"""; done() }
        vm.retry(notSentKey(vm))
        until("the running reply ends") { !vm.state.value.busy && polls.get() >= 1 }
        assertPosts(1)
    }

    @Test fun aRetryWhenTheServerCannotBeAskedPostsNothing() {
        postTurn = { MockResponse().setSocketPolicy(SocketPolicy.DISCONNECT_AFTER_REQUEST) }
        val vm = vm()
        sendHello(vm)
        until("the resend is offered") { !vm.state.value.busy && errors(vm).any { it.error is ChatError.NotSent } }
        status = "not json"
        vm.retry(notSentKey(vm))
        until("the row says maybe") { !vm.state.value.busy && errors(vm).any { it.error is ChatError.MaybeSent } }
        assertPosts(1)
    }

    @Test fun aStoredReplyNewerThanTheListGoesInBeforeTheLiveBubbleWhileAReplyRuns() {
        val vm = vm()
        sendHello(vm)
        until("the reply runs") { vm.state.value.busy && polls.get() >= 1 }
        page = """[{"id":9,"role":"assistant","content":"다른 폰의 답"}]"""
        backWhenIdle(vm)   // the owner comes back once: the news check reads the page
        until("the stored reply is on screen") { vm.state.value.items.any { it is ChatItem.Msg && it.id == 9L } }
        val items = vm.state.value.items
        val at = items.indexOfFirst { it is ChatItem.Msg && it.id == 9L }
        assertTrue("the live bubble comes after it", items.drop(at).any { it is ChatItem.Msg && it.mine })
        var found: OpenAt? = null
        vm.openAt(9L) { found = it }
        until("answer") { found != null }
        assertEquals(OpenAt.Shown, found)   // it is on screen now, while the reply runs
        poll = { done() }
        backWhenIdle(vm)
        until("the reply ends") { !vm.state.value.busy }
    }
}
