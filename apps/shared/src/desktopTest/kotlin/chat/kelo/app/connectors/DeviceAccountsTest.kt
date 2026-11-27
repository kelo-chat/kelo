package chat.kelo.app.connectors

import chat.kelo.app.core.KeloApi
import kotlinx.serialization.builtins.ListSerializer
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/** Several accounts of a code-connected service (Microsoft) against the server's answers (card A1), and a server from before. */
class DeviceAccountsTest {
    private fun providers(json: String): List<OAuthProvider> = KeloApi.json.decodeFromString(ListSerializer(OAuthProvider.serializer()), json)
    private fun flow(json: String): OAuthFlow = KeloApi.json.decodeFromString(OAuthFlow.serializer(), json)

    private val scopes = """[{"id":"all","label":"Mail, calendar and contacts","detail":"d"},{"id":"read","label":"Read only","detail":"d"}]"""
    private val before = """[{"id":"microsoft","item":"microsoft-api","name":"Microsoft","has_client_id":true,"connected":true,
        "account":"Microsoft · a@x.test","settings_url":"https://account.live.com/consent/Manage","help":[],"scopes":$scopes,"granted_scope":"all"}]"""
    private val now = """[{"id":"microsoft","item":"microsoft-api","name":"Microsoft","has_client_id":true,"connected":true,
        "account":"Microsoft · a@x.test","settings_url":"https://account.live.com/consent/Manage","help":[],"scopes":$scopes,"granted_scope":"all",
        "multi":true,"web":false,"accounts":[
          {"item":"microsoft-api","name":"outlook","address":"a@x.test","granted_scope":"all","problem":false},
          {"item":"microsoft-api-2","name":"outlook-2","address":"b@corp.test","granted_scope":"read","problem":true},
          {"name":"broken","address":"c@x.test"}]},
      {"id":"github","item":"github","name":"GitHub","has_client_id":true,"connected":true,"account":"GitHub · octo","multi":false,
        "accounts":[{"item":"github","name":"github","address":"octo","granted_scope":"repo","problem":false}]}]"""

    @Test fun aServerFromBeforeSeveralAccountsGivesTheOneAccountPanel() {
        val p = providers(before).single()
        assertFalse(p.multi)
        assertTrue(p.accounts.isEmpty())
        assertFalse(DeviceAccountRules.listMode(p))
        assertEquals(DeviceStep.CONNECTED, DeviceAccountRules.step(p, null, byCode = false, editingClientId = false, adding = false))
        assertEquals(DeviceStep.CONNECTED, DeviceAccountRules.step(p, null, byCode = false, editingClientId = false, adding = true))
        assertFalse(DeviceAccountRules.canGoBack(p, DeviceStep.START_CODE))
        assertEquals("all", DeviceAccountRules.detailScope(p)?.id)
        val f = flow("""{"id":"f1","provider":"microsoft","status":"connected","account":"a@x.test"}""")
        assertEquals("", f.item)
        assertNull(DeviceAccountRules.flowNote(f, ""))
    }

    @Test fun everyMicrosoftAccountIsListedByItsAddressWithItsOwnPermission() {
        val (ms, gh) = providers(now)
        assertTrue(DeviceAccountRules.listMode(ms))
        val list = DeviceAccountRules.accounts(ms)
        assertEquals("an entry without an item is left out", listOf("microsoft-api", "microsoft-api-2"), list.map { it.item })
        assertEquals(listOf("a@x.test", "b@corp.test"), list.map { DeviceAccountRules.title(it, ms.name) })
        assertEquals(listOf("Mail, calendar and contacts", "Read only"), list.map { DeviceAccountRules.scopeLabel(ms, it) })
        assertEquals(listOf(false, true), list.map { it.problem })
        assertNull("each account's block says its own permission", DeviceAccountRules.detailScope(ms))
        assertFalse("GitHub keeps its one-account panel", DeviceAccountRules.listMode(gh))
    }

    @Test fun anAccountWithoutAnAddressIsCalledByTheServiceNeverByItsItem() {
        assertEquals("Microsoft", DeviceAccountRules.title(OAuthAccount(item = "microsoft-api-2"), "Microsoft"))
        assertNull(DeviceAccountRules.scopeLabel(providers(now)[0], OAuthAccount(item = "x", grantedScope = "unknown")))
    }

    @Test fun addingAnotherAccountOpensTheCodeFormAlthoughOneIsConnected() {
        val ms = providers(now)[0]
        fun step(f: OAuthFlow?, adding: Boolean) = DeviceAccountRules.step(ms, f, byCode = false, editingClientId = false, adding = adding)
        assertEquals(DeviceStep.CONNECTED, step(null, adding = false))
        assertEquals(DeviceStep.START_CODE, step(null, adding = true))
        assertTrue(DeviceAccountRules.canGoBack(ms, DeviceStep.START_CODE))
        assertEquals(DeviceStep.WAITING, step(flow("""{"id":"f","status":"pending"}"""), adding = true))
        assertEquals(DeviceStep.CONNECTED, step(flow("""{"id":"f","status":"connected","item":"microsoft-api-3","added":true}"""), adding = true))
        assertEquals("a refused sign-in shows the form with its message", DeviceStep.START_CODE, step(flow("""{"id":"f","status":"error"}"""), adding = false))
        assertFalse(DeviceAccountRules.canGoBack(ms, DeviceStep.WAITING))
    }

    @Test fun theChatCardOffersNotifyOnlyAfterItsOwnSignInWhenAddingAnAccount() {
        assertTrue(DeviceAccountRules.notify(addAccount = false, signedIn = false))
        assertFalse(DeviceAccountRules.notify(addAccount = true, signedIn = false))
        assertTrue(DeviceAccountRules.notify(addAccount = true, signedIn = true))
    }

    @Test fun aSignInWithAnotherAccountOrAnAlreadyConnectedOneIsSaid() {
        val other = flow("""{"id":"f","status":"connected","account":"c@x.test","item":"microsoft-api-3","added":true,"other_account":true}""")
        assertEquals(FlowNote.OtherAccount("c@x.test"), DeviceAccountRules.flowNote(other, "microsoft-api-2"))
        val renewed = flow("""{"id":"f","status":"connected","account":"a@x.test","item":"microsoft-api","added":false,"other_account":false}""")
        assertEquals(FlowNote.Renewed("a@x.test"), DeviceAccountRules.flowNote(renewed, ""))
        assertNull("signing the same account in again says nothing", DeviceAccountRules.flowNote(renewed, "microsoft-api"))
        val added = flow("""{"id":"f","status":"connected","account":"d@x.test","item":"microsoft-api-3","added":true}""")
        assertNull(DeviceAccountRules.flowNote(added, ""))
        assertNull(DeviceAccountRules.flowNote(flow("""{"id":"f","status":"denied","item":"x"}"""), ""))
    }

    @Test fun theDetailPagesOwnDisconnectIsNotOfferedWhenThePanelListsSeveralAccounts() {
        val (ms, gh) = providers(now)
        assertFalse("each account has its own disconnect naming its address", DeviceAccountRules.headerDisconnect("device", "microsoft", ms))
        assertFalse("not before the provider is read", DeviceAccountRules.headerDisconnect("device", "microsoft", null))
        assertFalse("another provider's answer does not count", DeviceAccountRules.headerDisconnect("device", "microsoft", gh))
        assertTrue("one account (GitHub, or a server without A1)", DeviceAccountRules.headerDisconnect("device", "github", gh))
        assertTrue(DeviceAccountRules.headerDisconnect("device", "microsoft", providers(before).single()))
        assertTrue("other connectors keep it", DeviceAccountRules.headerDisconnect("mcp", "linear", null))
    }

    @Test fun theCardsStepIsRememberedAndARebuiltPanelStartsOnTheList() {
        assertTrue(DeviceAccountRules.addedAccount(flow("""{"id":"f","status":"connected","item":"microsoft-api-2","added":true}""")))
        assertFalse("a renewed account is not a new one", DeviceAccountRules.addedAccount(flow("""{"id":"f","status":"connected","item":"microsoft-api","added":false}""")))
        assertFalse(DeviceAccountRules.addedAccount(null))
        assertTrue(DeviceAccountRules.startsAdding(addAccount = true, signedIn = false))
        assertFalse("scrolled out and back after the sign-in: the list", DeviceAccountRules.startsAdding(addAccount = true, signedIn = true))
        assertTrue("a cleared flow does not hide it", DeviceAccountRules.notify(addAccount = true, signedIn = true))
    }
}
