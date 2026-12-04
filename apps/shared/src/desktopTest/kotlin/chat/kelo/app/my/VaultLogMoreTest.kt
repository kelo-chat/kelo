package chat.kelo.app.my

import chat.kelo.app.TestViewModels
import chat.kelo.app.my.MyFakeServer.Companion.ok
import chat.kelo.app.my.MyFakeServer.Companion.until
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.test.UnconfinedTestDispatcher
import kotlinx.coroutines.test.resetMain
import kotlinx.coroutines.test.setMain
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Before
import org.junit.Test

/** The vault log's "more" button, driven through the view model against a fake server: it asks one page more each time and stops
 *  when the server's rows run out (a short page). */
class VaultLogMoreTest {
    private val vms = TestViewModels()
    private var server: MyFakeServer? = null

    @Before fun main() { Dispatchers.setMain(UnconfinedTestDispatcher()) }

    @After fun stop() { vms.clear(); server?.shutdown(); Dispatchers.resetMain() }

    @Test fun theLogMoreAsksOnePageMoreEachTimeUntilTheRowsRunOut() {
        val asked = mutableListOf<String>()
        val fake = MyFakeServer { _, path, _ ->
            if (!path.startsWith("/api/vault/log")) return@MyFakeServer null
            asked += path
            val limit = path.substringAfter("limit=").toInt()
            val rows = (0 until minOf(limit, 230)).joinToString(",") { """{"ts":$it,"item":"item $it","action":"read","detail":"","ok":true}""" }
            ok("[$rows]")
        }.also { server = it }
        val vm = vms.make { VaultViewModel(fake.sessions()) }

        vm.loadLog()
        until("the first log page") { vm.state.value.log?.size == 200 }
        assertEquals(400, vm.state.value.logMore)          // a full page: one more page is offered (LOG_PAGE 200)

        vm.loadMoreLog()
        until("the second log page") { vm.state.value.log?.size == 230 }
        assertNull(vm.state.value.logMore)                 // a short page: the end, no more button
        assertEquals(listOf("/api/vault/log?limit=200", "/api/vault/log?limit=400"), asked)
    }
}
