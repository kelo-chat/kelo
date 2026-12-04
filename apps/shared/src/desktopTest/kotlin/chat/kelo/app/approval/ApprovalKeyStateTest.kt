package chat.kelo.app.approval

import chat.kelo.app.core.ApiError
import chat.kelo.app.core.KeloApi
import kotlinx.coroutines.async
import kotlinx.coroutines.runBlocking
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Test

/** What a failed approval-key registration is kept as, and which lines say it (docs/approval-signing.md). */
class ApprovalKeyStateTest {
    private fun err(status: Int, code: String? = null) = ApiError(status, "HTTP $status", code = code)

    @Test fun classifyTellsTheCasesApart() {
        val c = { e: ApiError -> ApprovalKeyRegistrar.classify(e) }
        assertEquals(ApprovalKeyState.SERVER_TOO_OLD, c(err(404)))
        assertEquals(ApprovalKeyState.PAIR_AGAIN, c(err(403, "signature_required")))
        assertEquals(ApprovalKeyState.PAIR_AGAIN, c(err(403, "bad_signature")))
        assertEquals(ApprovalKeyState.REFUSED, c(err(403, "no_device")))
        assertEquals(ApprovalKeyState.REFUSED, c(err(422)))
        for (passing in listOf(err(ApiError.NO_RESPONSE), err(500), err(503), err(408), err(429), err(401), err(426))) {
            assertNull("${passing.status}", c(passing))
        }
    }

    private class FakeSigner : ApprovalSigner {
        override val available = true
        val registeredAt = mutableSetOf<String>()
        override fun publicKey(): String? = "pub"
        override fun registered(serverUrl: String, publicKey: String) = serverUrl in registeredAt
        override fun markRegistered(serverUrl: String, publicKey: String) { registeredAt += serverUrl }
    }

    @Test fun theRegistrarKeepsTheStatePerServer() = runBlocking {
        val a = MockWebServer().apply { start() }
        val b = MockWebServer().apply { start() }
        try {
            val signer = FakeSigner()
            val apiA = KeloApi(a.url("/").toString().trimEnd('/'), "t")
            val apiB = KeloApi(b.url("/").toString().trimEnd('/'), "t")
            a.enqueue(MockResponse().setResponseCode(403).setBody("""{"detail":{"code":"signature_required","message":"x"}}"""))
            ApprovalKeyRegistrar.refresh(signer, apiA)
            assertEquals(ApprovalKeyState.PAIR_AGAIN, ApprovalKeyRegistrar.stateFor(apiA.baseUrl))
            assertEquals(false, apiA.baseUrl in signer.registeredAt)                       // not marked
            a.enqueue(MockResponse().setResponseCode(500).setBody("""{"detail":"boom"}"""))
            ApprovalKeyRegistrar.refresh(signer, apiA)
            assertEquals(ApprovalKeyState.PAIR_AGAIN, ApprovalKeyRegistrar.stateFor(apiA.baseUrl))   // a passing failure changes nothing
            assertEquals(ApprovalKeyState.UNKNOWN, ApprovalKeyRegistrar.stateFor(apiB.baseUrl))      // another server keeps its own
            a.enqueue(MockResponse().setBody("""{"ok":true,"approval_key":true}"""))
            ApprovalKeyRegistrar.refresh(signer, apiA)
            assertEquals(ApprovalKeyState.REGISTERED, ApprovalKeyRegistrar.stateFor(apiA.baseUrl.uppercase() + "/"))
            assertEquals(true, apiA.baseUrl in signer.registeredAt)
        } finally { a.shutdown(); b.shutdown() }
    }

    @Test fun alreadyRegisteredIsRegisteredWithoutACall() = runBlocking {
        val s = MockWebServer().apply { start() }
        try {
            val api = KeloApi(s.url("/").toString().trimEnd('/'), "t")
            val signer = FakeSigner().apply { registeredAt += api.baseUrl }
            ApprovalKeyRegistrar.refresh(signer, api)
            assertEquals(ApprovalKeyState.REGISTERED, ApprovalKeyRegistrar.stateFor(api.baseUrl))
            assertEquals(0, s.requestCount)
        } finally { s.shutdown() }
    }

    @Test fun anOlderServerSaysNothingAndIsKeptApart() = runBlocking {
        val s = MockWebServer().apply { start() }
        try {
            val api = KeloApi(s.url("/").toString().trimEnd('/'), "t")
            s.enqueue(MockResponse().setResponseCode(404).setBody("""{"detail":"no such route"}"""))
            ApprovalKeyRegistrar.refresh(FakeSigner(), api)
            assertEquals(ApprovalKeyState.SERVER_TOO_OLD, ApprovalKeyRegistrar.stateFor(api.baseUrl))
            assertNull(ApprovalKeyNotice.line(ApprovalKeyState.SERVER_TOO_OLD))
        } finally { s.shutdown() }
    }

    @Test fun noticeLinesAreOnlyForTheTwoStatesThatKeepPaymentsFromBeingApproved() {
        assertNotNull(ApprovalKeyNotice.line(ApprovalKeyState.PAIR_AGAIN))
        assertNotNull(ApprovalKeyNotice.line(ApprovalKeyState.REFUSED))
        assertEquals(false, ApprovalKeyNotice.line(ApprovalKeyState.PAIR_AGAIN) == ApprovalKeyNotice.line(ApprovalKeyState.REFUSED))
        for (s in listOf(ApprovalKeyState.UNKNOWN, ApprovalKeyState.REGISTERED, ApprovalKeyState.SERVER_TOO_OLD)) assertNull(ApprovalKeyNotice.line(s))
    }

    @Test fun twoRegistrationsAtOnceAreOneRequestAndNeverAFalsePairAgain() = runBlocking {
        val s = MockWebServer().apply { start() }
        try {
            val api = KeloApi(s.url("/").toString().trimEnd('/'), "t")
            val signer = FakeSigner()
            s.enqueue(MockResponse().setBody("""{"ok":true,"approval_key":true}"""))
            s.enqueue(MockResponse().setResponseCode(403).setBody("""{"detail":{"code":"signature_required","message":"x"}}"""))   // what a second POST would get
            kotlinx.coroutines.coroutineScope {
                val a = async { ApprovalKeyRegistrar.refresh(signer, api) }
                val b = async { ApprovalKeyRegistrar.refresh(signer, api) }
                a.await(); b.await()
            }
            assertEquals(1, s.requestCount)                                   // the second waited, saw the key registered, sent nothing
            assertEquals(ApprovalKeyState.REGISTERED, ApprovalKeyRegistrar.stateFor(api.baseUrl))
        } finally { s.shutdown() }
    }

    @Test fun a403AfterAnUnansweredTryIsPairAgainToo() = runBlocking {
        val s = MockWebServer().apply { start() }
        try {
            val api = KeloApi(s.url("/").toString().trimEnd('/'), "t")
            val signer = FakeSigner()
            s.enqueue(MockResponse().setResponseCode(503))                    // no clear answer
            ApprovalKeyRegistrar.refresh(signer, api)
            s.enqueue(MockResponse().setResponseCode(403).setBody("""{"detail":{"code":"signature_required","message":"x"}}"""))
            ApprovalKeyRegistrar.refresh(signer, api)                        // the server answers 200 to its own key: a 403 is ANOTHER key
            assertEquals(ApprovalKeyState.PAIR_AGAIN, ApprovalKeyRegistrar.stateFor(api.baseUrl))
        } finally { s.shutdown() }
    }

    @Test fun aFirstEverRefusalIsStillPairAgainAndSignOutClearsIt() = runBlocking {
        val s = MockWebServer().apply { start() }
        try {
            val api = KeloApi(s.url("/").toString().trimEnd('/'), "t")
            s.enqueue(MockResponse().setResponseCode(403).setBody("""{"detail":{"code":"signature_required","message":"x"}}"""))
            ApprovalKeyRegistrar.refresh(FakeSigner(), api)
            assertEquals(ApprovalKeyState.PAIR_AGAIN, ApprovalKeyRegistrar.stateFor(api.baseUrl))
            ApprovalKeyRegistrar.forget(api.baseUrl)                          // signed out / paired again / the key was made again
            assertEquals(ApprovalKeyState.UNKNOWN, ApprovalKeyRegistrar.stateFor(api.baseUrl))
        } finally { s.shutdown() }
    }

    @Test fun twoServersKeepTheirOwnLines() {
        // the line a screen shows is for the server that screen talks to
        val a = "https://a.example"; val b = "https://b.example"
        ApprovalKeyRegistrar.forget(a); ApprovalKeyRegistrar.forget(b)
        assertEquals(ApprovalKeyState.UNKNOWN, ApprovalKeyRegistrar.stateFor(b))
    }
}
