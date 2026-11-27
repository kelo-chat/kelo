package chat.kelo.app.my

import chat.kelo.app.chat.ModelChoice
import chat.kelo.app.chat.WorkLook
import chat.kelo.app.chat.ProviderInfo
import chat.kelo.app.core.KeloApi
import chat.kelo.app.core.Profile
import chat.kelo.app.platform.FilePicker
import chat.kelo.app.platform.LocationAccess
import chat.kelo.app.platform.PhoneLocation
import chat.kelo.app.platform.PickedFile
import chat.kelo.app.platform.PickedImage
import chat.kelo.app.platform.SaveTarget
import chat.kelo.app.platform.SettingsPage
import chat.kelo.app.platform.SystemSettings
import chat.kelo.app.my.MyFakeServer.Companion.fail
import chat.kelo.app.my.MyFakeServer.Companion.ok
import chat.kelo.app.my.MyFakeServer.Companion.until
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.test.UnconfinedTestDispatcher
import kotlinx.coroutines.test.resetMain
import kotlinx.coroutines.test.setMain
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test

/**
 * The My pages' view models against a local fake server: one happy path and one failure for each, with the state they expose and the
 * calls they make. Nothing here reaches a real server.
 */
@OptIn(ExperimentalCoroutinesApi::class)
class SettingsViewModelsTest {
    private val vms = chat.kelo.app.TestViewModels()
    private var server: MyFakeServer? = null

    @Before fun main() { Dispatchers.setMain(UnconfinedTestDispatcher()) }

    @After fun stop() { vms.clear(); server?.shutdown(); Dispatchers.resetMain() }

    private fun serve(answer: (String, String, String) -> okhttp3.mockwebserver.MockResponse?): MyFakeServer = MyFakeServer(answer).also { server = it }

    private val texts = ModelTexts(listFailed = "list failed", installed = "installed", chooseModel = "choose a model", urlProblems = emptyMap())

    // ---- model

    @Test fun theModelPageSavesTheChoiceAndHandsBackTheProfile() {
        val s = serve { m, p, _ ->
            when {
                m == "PUT" && p == "/api/profile" -> ok("""{"provider":"anthropic","model":"opus"}""")
                m == "GET" && p.startsWith("/api/providers") -> ok("[]")
                else -> null
            }
        }
        val vm = vms.make { ModelSettingsViewModel(s.sessions(), Profile(provider = "anthropic", model = "opus"), texts) }
        var saved: Profile? = null
        vm.save { saved = it }
        until("the saved profile") { saved != null }
        assertEquals("opus", saved!!.model)
        assertTrue(s.saw("PUT /api/profile"))
        assertFalse(vm.state.value.saving)
    }

    @Test fun aRefusedModelSaveKeepsThePageOpenWithTheReason() {
        val s = serve { m, p, _ -> if (m == "PUT" && p == "/api/profile") fail(400, "no such model") else if (p.startsWith("/api/providers")) ok("[]") else null }
        val vm = vms.make { ModelSettingsViewModel(s.sessions(), Profile(provider = "anthropic", model = "x"), texts) }
        var saved = false
        vm.save { saved = true }
        until("the error") { vm.state.value.error.isNotEmpty() }
        assertEquals("no such model", vm.state.value.error)
        assertFalse(saved)
    }

    @Test fun aBackgroundProviderWithoutAModelIsNotSent() {
        val s = serve { _, p, _ -> if (p.startsWith("/api/providers")) ok("[]") else null }
        val vm = vms.make { ModelSettingsViewModel(s.sessions(), Profile(), texts) }
        vm.pickBackground(ModelChoice("openai", ""))
        vm.save {}
        assertEquals("choose a model", vm.state.value.error)
        assertFalse(s.saw("PUT /api/profile"))
    }

    @Test fun addingAnEndpointSendsNameAndBaseUrl() {
        var postBody: String? = null
        val s = serve { m, p, b ->
            when {
                m == "POST" && p == "/api/providers/custom-endpoints" -> {
                    postBody = b
                    ok("""{"id":"custom-home-ollama","name":"Home Ollama","base_url":"http://192.168.0.10:11434/v1","transport":"chat_completions"}""")
                }
                m == "GET" && p.startsWith("/api/providers") -> ok("""[{"name":"custom-home-ollama","display_name":"Home Ollama","user_endpoint":true}]""")
                m == "GET" && p.startsWith("/api/models") -> ok("""{"provider":"custom-home-ollama","models":["llama3"]}""")
                else -> null
            }
        }
        val vm = vms.make { ModelSettingsViewModel(s.sessions(), Profile(), texts) }
        vm.addEndpoint("Home Ollama", "http://192.168.0.10:11434/v1")
        until("endpoint added") { postBody != null }
        assertTrue(postBody!!.contains("Home Ollama"))
        assertTrue(postBody!!.contains("http://192.168.0.10:11434/v1"))
        until("selected new provider") { vm.state.value.provider == "custom-home-ollama" }
    }

    @Test fun deletingAnInUseEndpointShowsTheInUseMessage() {
        val s = serve { m, p, _ ->
            when {
                m == "DELETE" && p == "/api/providers/custom-endpoints/custom-home-ollama" ->
                    okhttp3.mockwebserver.MockResponse().setResponseCode(409).setBody("""{"code":"in_use","detail":{"code":"in_use"}}""")
                m == "GET" && p.startsWith("/api/providers") -> ok("[]")
                else -> null
            }
        }
        val t = ModelTexts(
            listFailed = "list failed", installed = "installed", chooseModel = "choose a model",
            urlProblems = emptyMap(), endpointInUse = "This is the endpoint of the model in use.",
        )
        val vm = vms.make { ModelSettingsViewModel(s.sessions(), Profile(provider = "custom-home-ollama"), t) }
        vm.deleteEndpoint("custom-home-ollama")
        until("in use message") { vm.state.value.endpointMessage.isNotEmpty() }
        assertEquals("This is the endpoint of the model in use.", vm.state.value.endpointMessage)
    }

    @Test fun providerInfoDecodesUserEndpoint() {
        val json = """{"name":"custom-ollama","display_name":"Ollama","user_endpoint":true}"""
        val info = KeloApi.json.decodeFromString<ProviderInfo>(json)
        assertTrue(info.userEndpoint)
        val defaultInfo = KeloApi.json.decodeFromString<ProviderInfo>("""{"name":"anthropic"}""")
        assertFalse(defaultInfo.userEndpoint)
    }

    @Test fun pickingClaudeAsksBeforeAnyDownload() {
        val s = serve { m, p, _ ->
            when {
                m == "GET" && p.startsWith("/api/providers") -> ok("""[
                    {"name":"anthropic","display_name":"Anthropic"},
                    {"name":"claude","display_name":"Claude","download":{"state":"absent","can_manage":true,"product":"Claude Code"}}
                ]""")
                else -> null
            }
        }
        val vm = vms.make { ModelSettingsViewModel(s.sessions(), Profile(provider = "anthropic"), texts) }
        until("providers loaded") { vm.state.value.providers.size >= 2 }
        vm.pickProvider("claude")
        assertEquals("claude", vm.state.value.provider)
        assertNotNull(vm.state.value.askDownload)
        assertEquals("claude", vm.state.value.askDownload!!.name)
        assertFalse(s.saw("POST /api/providers/claude/download"))
    }

    @Test fun theConfirmWaitsForTheWorkListOfARestart() {
        val s = serve { m, p, _ ->
            when {
                m == "GET" && p.startsWith("/api/providers") -> ok("""[
                    {"name":"anthropic","display_name":"Anthropic"},
                    {"name":"claude","display_name":"Claude","download":{"state":"absent","can_manage":true,"product":"Claude Code","restart":true,"took":412.5}}
                ]""")
                m == "GET" && p.startsWith("/api/server-update/work") -> ok("""{"items":[],"within":412}""")
                else -> null
            }
        }
        val vm = vms.make { ModelSettingsViewModel(s.sessions(), Profile(provider = "anthropic"), texts) }
        until("providers loaded") { vm.state.value.providers.size >= 2 }
        vm.pickProvider("claude")
        assertNotNull(vm.state.value.askDownload)                      // the confirm is asked for ...
        until("the work list read") { vm.downloads.work.value?.second is WorkLook.Loaded }   // ... and its look comes when the read ends
        assertEquals("claude", vm.downloads.work.value!!.first)
        assertTrue(s.saw("GET /api/server-update/work?within=412"))
    }

    @Test fun aConfirmedDownloadPollsUntilReady() {
        Dispatchers.setMain(Dispatchers.Default)
        try {
            var ready = false
            var pollCount = 0
            val s = serve { m, p, _ ->
                when {
                    m == "POST" && p == "/api/providers/claude/download" -> ok("""{"state":"downloading","step":"preparing","can_manage":true,"product":"Claude Code"}""")
                    m == "GET" && p == "/api/providers/claude/download" -> {
                        pollCount++
                        if (pollCount == 1) {
                            ok("""{"state":"downloading","step":"building","can_manage":true,"product":"Claude Code"}""")
                        } else {
                            ready = true
                            ok("""{"state":"ready","can_manage":true,"product":"Claude Code"}""")
                        }
                    }
                    m == "GET" && p.startsWith("/api/providers") -> ok("""[
                        {"name":"claude","display_name":"Claude","download":{"state":"${if (ready) "ready" else "absent"}","can_manage":true,"product":"Claude Code"}}
                    ]""")
                    else -> null
                }
            }
            val vm = vms.make { ModelSettingsViewModel(s.sessions(), Profile(), texts, pollDelayMs = 10L) }
            until("providers loaded") { vm.state.value.providers.isNotEmpty() }
            val claude = vm.state.value.providers.first { it.name == "claude" }
            vm.startDownload(claude)
            until("finished polling and ready") {
                val p = vm.state.value.providers.firstOrNull { it.name == "claude" }
                p?.download?.state == "ready"
            }
            assertTrue(s.saw("POST /api/providers/claude/download"))
            assertTrue(pollCount >= 2)
        } finally {
            Dispatchers.setMain(UnconfinedTestDispatcher())
        }
    }

    @Test fun saveIsNeverOffWithoutAWord() {
        // card 3 review point 1: a changed model that is not downloaded is sent; the server's 409 sentence is shown under Save
        val reason = "Claude is not on your Kelo server yet. Download it first in My -> Model (in the newest Kelo app)."
        val s = serve { m, p, _ ->
            when {
                m == "PUT" && p == "/api/profile" -> fail(409, reason)
                m == "GET" && p.startsWith("/api/providers") -> ok("""[
                    {"name":"anthropic","display_name":"Anthropic"},
                    {"name":"claude","display_name":"Claude","download":{"state":"absent","can_manage":true,"product":"Claude Code"}}
                ]""")
                else -> null
            }
        }
        val vm = vms.make { ModelSettingsViewModel(s.sessions(), Profile(provider = "anthropic"), texts) }
        until("providers loaded") { vm.state.value.providers.size >= 2 }
        vm.pickFallback(chat.kelo.app.chat.ModelChoice("claude", "claude-sonnet"))
        vm.save { }
        until("the server's reason is shown") { vm.state.value.error == reason }
        assertTrue(s.saw("PUT /api/profile"))
    }

    @Test fun pickingANotDownloadedFallbackOrBackgroundAsksToo() {
        val s = serve { m, p, _ ->
            when {
                m == "GET" && p.startsWith("/api/providers") -> ok("""[
                    {"name":"anthropic","display_name":"Anthropic"},
                    {"name":"claude","display_name":"Claude","download":{"state":"absent","can_manage":true,"product":"Claude Code"}}
                ]""")
                else -> null
            }
        }
        val vm = vms.make { ModelSettingsViewModel(s.sessions(), Profile(provider = "anthropic"), texts) }
        until("providers loaded") { vm.state.value.providers.size >= 2 }
        vm.pickFallback(chat.kelo.app.chat.ModelChoice("claude", ""))
        assertEquals("claude", vm.state.value.askDownload?.name)
        vm.dismissDownload()
        vm.pickFallback(chat.kelo.app.chat.ModelChoice("claude", "claude-sonnet"))     // a model inside the same provider: no ask
        assertNull(vm.state.value.askDownload)
        vm.pickBackground(chat.kelo.app.chat.ModelChoice("claude", ""))
        assertEquals("claude", vm.state.value.askDownload?.name)
        assertFalse(s.saw("POST /api/providers/claude/download"))
    }

    @Test fun aRefusedDownloadDoesNotAskAgainByItself() {
        // card 3 review 2, point 1: a pick asks once; a refused start, its reload, a cancel or a delete never reopens the confirm
        val s = serve { m, p, _ ->
            when {
                m == "POST" && p == "/api/providers/claude/download" -> fail(409, "Not enough free space on the computer the Kelo server is installed on")
                m == "GET" && p.startsWith("/api/providers") -> ok("""[
                    {"name":"anthropic","display_name":"Anthropic"},
                    {"name":"claude","display_name":"Claude","download":{"state":"absent","can_manage":true,"product":"Claude Code"}}
                ]""")
                else -> null
            }
        }
        val vm = vms.make { ModelSettingsViewModel(s.sessions(), Profile(provider = "anthropic"), texts) }
        until("providers loaded") { vm.state.value.providers.size >= 2 }
        vm.pickProvider("claude")
        assertEquals("claude", vm.state.value.askDownload?.name)
        vm.dismissDownload()
        vm.startDownload(vm.state.value.providers.first { it.name == "claude" })
        until("the refusal is shown") { vm.downloads.problem.value != null }
        until("the provider list is reloaded after the refusal") { s.requests.count { it.startsWith("GET /api/providers") } >= 2 }
        Thread.sleep(200)
        assertNull(vm.state.value.askDownload)
    }

    @Test fun aRefusedSaveReasonIsClearedByANewDownload() {
        // card 3 review 2, point 4: the old reason under Save goes when the user starts the download it asked for
        val reason = "Claude is not on your Kelo server yet. Download it first in My -> Model (in the newest Kelo app)."
        val s = serve { m, p, _ ->
            when {
                m == "PUT" && p == "/api/profile" -> fail(409, reason)
                m == "POST" && p == "/api/providers/claude/download" -> ok("""{"state":"downloading","step":"preparing","can_manage":true}""")
                m == "GET" && p.startsWith("/api/providers") -> ok("""[
                    {"name":"anthropic","display_name":"Anthropic"},
                    {"name":"claude","display_name":"Claude","download":{"state":"absent","can_manage":true,"product":"Claude Code"}}
                ]""")
                else -> null
            }
        }
        val vm = vms.make { ModelSettingsViewModel(s.sessions(), Profile(provider = "anthropic"), texts) }
        until("providers loaded") { vm.state.value.providers.size >= 2 }
        vm.pickFallback(chat.kelo.app.chat.ModelChoice("claude", "claude-sonnet"))
        vm.save { }
        until("the server's reason is shown") { vm.state.value.error == reason }
        vm.startDownload(vm.state.value.providers.first { it.name == "claude" })
        assertEquals("", vm.state.value.error)
    }

    @Test fun aConsentAskedByTheDownloadIsRememberedForTheScreenToAnswer() {
        // card 3 review 2, point 6: a 428 on the download start asks for the consent, then the page starts the download again
        val s = serve { m, p, _ ->
            when {
                m == "POST" && p == "/api/providers/claude/download" -> fail(428, "consent_required:claude")
                m == "GET" && p.startsWith("/api/providers") -> ok("""[
                    {"name":"anthropic","display_name":"Anthropic"},
                    {"name":"claude","display_name":"Claude","download":{"state":"absent","can_manage":true,"product":"Claude Code"}}
                ]""")
                else -> null
            }
        }
        val vm = vms.make { ModelSettingsViewModel(s.sessions(), Profile(provider = "anthropic"), texts) }
        until("providers loaded") { vm.state.value.providers.size >= 2 }
        vm.startDownload(vm.state.value.providers.first { it.name == "claude" })
        until("the consent is asked") { vm.state.value.consentFor != null }
        assertEquals("claude", vm.state.value.consentFor?.name)
        assertTrue(vm.state.value.consentThenDownload)
        vm.consentHandled()
        assertNull(vm.state.value.consentFor)
        assertFalse(vm.state.value.consentThenDownload)
    }

    @Test fun aRefusalFromTheServerShowsItsReasonAsItIs() {
        val reason = "Claude is not downloaded on your Kelo server yet."
        val s = serve { m, p, _ ->
            when {
                m == "PUT" && p == "/api/profile" -> okhttp3.mockwebserver.MockResponse().setResponseCode(409).setBody("""{"detail":"$reason"}""")
                m == "GET" && p.startsWith("/api/providers") -> ok("""[{"name":"claude","display_name":"Claude","download":{"state":"ready","can_manage":true,"product":"Claude Code"}}]""")
                else -> null
            }
        }
        val vm = vms.make { ModelSettingsViewModel(s.sessions(), Profile(provider = "anthropic", model = "x"), texts) }
        until("providers loaded") { vm.state.value.providers.isNotEmpty() }
        var saved = false
        vm.save { saved = true }   // the page keeps the choice (it is the saved one); the server refuses it with its reason
        until("the error") { vm.state.value.error.isNotEmpty() }
        assertEquals(reason, vm.state.value.error)
        assertFalse(saved)
    }

    @Test fun deletingTheMainModelShowsTheReason() {
        val s = serve { m, p, _ ->
            when {
                m == "DELETE" && p == "/api/providers/claude/download" ->
                    okhttp3.mockwebserver.MockResponse().setResponseCode(409).setBody("""{"code":"main_model_uses_download","detail":"This is your main model."}""")
                m == "GET" && p.startsWith("/api/providers") -> ok("""[
                    {"name":"claude","display_name":"Claude","download":{"state":"ready","can_manage":true,"product":"Claude Code"}}
                ]""")
                else -> null
            }
        }
        val t = ModelTexts(listFailed = "list failed", installed = "installed", chooseModel = "choose a model", urlProblems = emptyMap(), cliDeleteMain = "This is your main model. Choose another main model first.")
        val vm = vms.make { ModelSettingsViewModel(s.sessions(), Profile(provider = "claude"), t) }
        until("providers loaded") { vm.state.value.providers.isNotEmpty() }
        val claude = vm.state.value.providers.first { it.name == "claude" }
        vm.deleteDownload(claude)
        until("delete error shown") { vm.downloads.problem.value != null }
        assertEquals("This is your main model. Choose another main model first.", vm.downloads.problem.value?.second)
    }

    @Test fun deletingWithoutTickingKeepsTheSignIn() {
        val s = serve { m, p, _ ->
            when {
                m == "DELETE" && p == "/api/providers/claude/download" ->
                    ok("""{"ok":true,"fallback_cleared":false,"background_cleared":false,"login_removed":false}""")
                m == "GET" && p == "/api/profile" -> ok("""{"provider":"openai","model":"gpt-4o"}""")
                m == "GET" && p.startsWith("/api/providers") -> ok("""[
                    {"name":"claude","display_name":"Claude","download":{"state":"ready","can_manage":true,"product":"Claude Code"}}
                ]""")
                else -> null
            }
        }
        val vm = vms.make { ModelSettingsViewModel(s.sessions(), Profile(provider = "openai"), texts) }
        until("providers loaded") { vm.state.value.providers.isNotEmpty() }
        val claude = vm.state.value.providers.first { it.name == "claude" }
        vm.deleteDownload(claude, withLogin = false)
        until("deleted") { s.saw("DELETE /api/providers/claude/download") }
        assertFalse(s.saw("DELETE /api/providers/claude/download?login=1"))
    }

    @Test fun deletingWithTickingSendsLoginQuery() {
        val s = serve { m, p, _ ->
            when {
                m == "DELETE" && p == "/api/providers/claude/download?login=1" ->
                    ok("""{"ok":true,"fallback_cleared":false,"background_cleared":false,"login_removed":true}""")
                m == "GET" && p == "/api/profile" -> ok("""{"provider":"openai","model":"gpt-4o"}""")
                m == "GET" && p.startsWith("/api/providers") -> ok("""[
                    {"name":"claude","display_name":"Claude","download":{"state":"ready","can_manage":true,"product":"Claude Code"}}
                ]""")
                else -> null
            }
        }
        val vm = vms.make { ModelSettingsViewModel(s.sessions(), Profile(provider = "openai"), texts) }
        until("providers loaded") { vm.state.value.providers.isNotEmpty() }
        val claude = vm.state.value.providers.first { it.name == "claude" }
        vm.deleteDownload(claude, withLogin = true)
        until("deleted with login") { s.saw("DELETE /api/providers/claude/download?login=1") }
    }

    private val subscription = "claude-subscription-directsdk-experimental"

    @Test fun aCancelIsFollowedUntilTheBuildStops() {
        Dispatchers.setMain(Dispatchers.Default)
        try {
            val name = subscription
            var cancelled = false
            var viewsAfterCancel = 0
            fun state() = if (cancelled && viewsAfterCancel >= 2) "absent" else "downloading"
            val s = serve { m, p, _ ->
                when {
                    m == "DELETE" && p == "/api/providers/$name/download" -> {
                        cancelled = true
                        ok("""{"ok":true,"fallback_cleared":false,"background_cleared":false,"download":{"state":"downloading","step":"building","can_manage":true,"product":"Claude Code"}}""")
                    }
                    m == "GET" && p == "/api/providers/$name/download" -> {
                        if (cancelled) viewsAfterCancel++
                        ok("""{"state":"${state()}","step":"building","can_manage":true,"product":"Claude Code"}""")
                    }
                    m == "GET" && p.startsWith("/api/providers") -> ok("""[
                        {"name":"$name","display_name":"Claude","download":{"state":"${state()}","step":"building","can_manage":true,"product":"Claude Code"}}
                    ]""")
                    else -> null
                }
            }
            val vm = vms.make { ModelSettingsViewModel(s.sessions(), Profile(provider = "openai"), texts, pollDelayMs = 10L) }
            until("providers loaded") { vm.state.value.providers.isNotEmpty() }
            vm.cancelDownload(vm.state.value.providers.first { it.name == name })
            until("the cancel is followed until the build stopped") {
                vm.state.value.providers.first { it.name == name }.download?.state == "absent"
            }
            assertTrue(s.saw("DELETE /api/providers/$name/download"))
            assertFalse(s.saw("DELETE /api/providers/$name/download?login=1"))
            assertTrue(viewsAfterCancel >= 2)
        } finally {
            Dispatchers.setMain(UnconfinedTestDispatcher())
        }
    }

    @Test fun aDeleteIsFollowedUntilItEnds() {
        Dispatchers.setMain(Dispatchers.Default)
        try {
            val name = subscription
            var deleted = false
            var viewsAfterDelete = 0
            fun state() = when {
                !deleted -> "ready"
                viewsAfterDelete >= 2 -> "absent"
                else -> "removing"
            }
            val s = serve { m, p, _ ->
                when {
                    m == "DELETE" && p == "/api/providers/$name/download" -> {
                        deleted = true
                        ok("""{"ok":true,"fallback_cleared":false,"background_cleared":false,"download":{"state":"removing","can_manage":true,"product":"Claude Code"}}""")
                    }
                    m == "GET" && p == "/api/providers/$name/download" -> {
                        if (deleted) viewsAfterDelete++
                        ok("""{"state":"${state()}","can_manage":true,"product":"Claude Code"}""")
                    }
                    m == "GET" && p == "/api/profile" -> ok("""{"provider":"openai","model":"gpt-4o"}""")
                    m == "GET" && p.startsWith("/api/providers") -> ok("""[
                        {"name":"$name","display_name":"Claude","download":{"state":"${state()}","can_manage":true,"product":"Claude Code"}}
                    ]""")
                    else -> null
                }
            }
            val vm = vms.make { ModelSettingsViewModel(s.sessions(), Profile(provider = "openai"), texts, pollDelayMs = 10L) }
            until("providers loaded") { vm.state.value.providers.isNotEmpty() }
            vm.deleteDownload(vm.state.value.providers.first { it.name == name })
            until("the delete is followed until it ended") {
                vm.state.value.providers.first { it.name == name }.download?.state == "absent"
            }
            assertTrue(viewsAfterDelete >= 2)
        } finally {
            Dispatchers.setMain(UnconfinedTestDispatcher())
        }
    }

    @Test fun aPageOpenedDuringADownloadFollowsIt() {
        Dispatchers.setMain(Dispatchers.Default)
        try {
            val name = subscription
            var views = 0
            fun state() = if (views >= 2) "ready" else "downloading"
            val s = serve { m, p, _ ->
                when {
                    m == "GET" && p == "/api/providers/$name/download" -> {
                        views++
                        ok("""{"state":"${state()}","step":"building","can_manage":true,"product":"Claude Code"}""")
                    }
                    m == "GET" && p.startsWith("/api/providers") -> ok("""[
                        {"name":"$name","display_name":"Claude","download":{"state":"${state()}","step":"building","can_manage":true,"product":"Claude Code"}}
                    ]""")
                    else -> null
                }
            }
            val vm = vms.make { ModelSettingsViewModel(s.sessions(), Profile(provider = "openai"), texts, pollDelayMs = 10L) }
            until("the running download is followed without any tap") {
                vm.state.value.providers.firstOrNull { it.name == name }?.download?.state == "ready"
            }
            assertTrue(views >= 2)
        } finally {
            Dispatchers.setMain(UnconfinedTestDispatcher())
        }
    }

    // ---- notifications and briefing

    @Test fun theNotifyPageLoadsItsBlocksAndTellsAMissingOneApart() {
        val s = serve { m, p, _ ->
            when {
                m == "GET" && p == "/api/proactive" -> ok("""{"enabled":true,"daily_total":4}""")
                m == "GET" && p == "/api/checklist" -> fail(404, "gone")
                else -> null
            }
        }
        val vm = vms.make { NotifySettingsViewModel(s.sessions()) }
        until("the blocks") { vm.state.value.proactive != null && vm.state.value.checklistMissing }
        assertEquals(4, vm.state.value.proactive!!.dailyTotal)
        assertNull(vm.state.value.checklist)
    }

    @Test fun aRefusedNotifyChangeIsAToastNotAnErrorBlock() {
        val s = serve { m, p, _ ->
            when {
                m == "GET" && p == "/api/proactive" -> ok("""{"enabled":false}""")
                m == "PUT" && p == "/api/proactive" -> fail(400, "too many")
                else -> null
            }
        }
        val vm = vms.make { NotifySettingsViewModel(s.sessions()) }
        until("loaded") { vm.state.value.proactive != null }
        vm.putProactive(buildJsonObject { put("enabled", true) })
        assertEquals("too many", runBlocking { vm.notices.first() })
        assertFalse(vm.state.value.proactive!!.enabled)
    }

    @Test fun theBriefingLoadsAndAnOlderServerWithoutOneIsMarkedMissing() {
        val s = serve { m, p, _ ->
            when {
                m == "GET" && p == "/api/briefing" -> ok("""{"enabled":true,"time_mode":"fixed"}""")
                m == "GET" && p == "/api/briefing/sources" -> ok("""{"calendar":{"accounts":[{"id":"a","name":"Cal","on":true}]}}""")
                else -> null
            }
        }
        val vm = vms.make { BriefingSettingsViewModel(s.sessions(), null, SystemSettings.None) }
        until("settings and sources") { vm.state.value.settings != null && vm.state.value.sources != null }
        assertEquals("fixed", vm.state.value.settings!!.timeMode)
        assertTrue(vm.state.value.granted)   // a device without a location permission never asks

        val old = serve { _, _, _ -> null }
        val vm2 = vms.make { BriefingSettingsViewModel(old.sessions(), null, SystemSettings.None) }
        until("missing") { vm2.state.value.missing }
    }

    @Test fun aRefusedSourceSwitchIsAToastAndTheSwitchIsShownAtOnce() {
        val s = serve { m, p, _ ->
            when {
                m == "GET" && p == "/api/briefing/sources" -> ok("""{"mail":{"accounts":[{"id":"m1","on":true}]}}""")
                m == "PUT" && p == "/api/briefing/sources" -> fail(500, "down")
                else -> null
            }
        }
        val vm = vms.make { BriefingSettingsViewModel(s.sessions(), null, SystemSettings.None) }
        until("sources") { vm.state.value.sources != null }
        vm.flipSource("mail", "m1", false)
        assertEquals("down", runBlocking { vm.notices.first() })
    }

    @Test fun briefingLocationServicesOffOpensLocationSettings() {
        val s = serve { _, _, _ -> null }
        val settings = object : SystemSettings {
            var opened: SettingsPage? = null
            override fun canOpen(page: SettingsPage) = true
            override fun open(page: SettingsPage) { opened = page }
        }
        val loc = object : PhoneLocation {
            override fun servicesOn() = false
            override fun granted() = false
            override fun blocked() = false
            override suspend fun request() = LocationAccess.DENIED
            override suspend fun send(api: chat.kelo.app.core.KeloApi, force: Boolean) {}
            override suspend fun read(): kotlinx.serialization.json.JsonObject? = null
        }
        val vm = vms.make { BriefingSettingsViewModel(s.sessions(), loc, settings) }
        vm.allowPlace()
        assertEquals(SettingsPage.LOCATION, settings.opened)
        assertFalse(vm.state.value.servicesOn)
    }

    // ---- operator

    @Test fun theOperatorPageLoadsItsCards() {
        val s = serve { m, p, _ ->
            when {
                m == "GET" && p == "/api/operator/firebase" -> ok("""{"enabled":true,"project_id":"p1"}""")
                m == "GET" && p == "/api/operator/cloudflare" -> ok("""{"zone_name":"kelo.example","max_names":50}""")
                m == "GET" && p == "/api/operator/beta" -> ok("""{"open":2}""")
                m == "GET" && p.startsWith("/api/operator/reports") -> ok("""{"open":1,"receiving":true}""")
                else -> null
            }
        }
        val vm = vms.make { OperatorViewModel(s.sessions(), NoFiles) }
        until("all cards") { val u = vm.state.value; u.firebase.config != null && u.cloudflare.config != null && u.beta.data != null && u.reports.data != null }
        assertEquals("p1", vm.state.value.firebase.config!!.projectId)
        assertEquals("kelo.example", vm.state.value.cloudflare.form.zoneName)
    }

    @Test fun aBadCloudflareFormIsRefusedBeforeAnythingIsSent() {
        val s = serve { m, p, _ -> if (m == "GET" && p == "/api/operator/cloudflare") ok("""{}""") else null }
        val vm = vms.make { OperatorViewModel(s.sessions(), NoFiles) }
        until("cloudflare") { vm.state.value.cloudflare.config != null }
        vm.editCloudflare(vm.state.value.cloudflare.form.copy(accountId = "not-hex"))
        vm.saveCloudflare()
        assertTrue(vm.state.value.cloudflare.problem is OperatorProblem.App)
        assertFalse(s.saw("PUT /api/operator/cloudflare"))
    }

    @Test fun aServerRefusalOnTheCloudflareSaveShowsItsOwnWords() {
        val s = serve { m, p, _ ->
            when {
                m == "GET" && p == "/api/operator/cloudflare" -> ok("""{}""")
                m == "PUT" && p == "/api/operator/cloudflare" -> fail(400, "bad token")
                else -> null
            }
        }
        val vm = vms.make { OperatorViewModel(s.sessions(), NoFiles) }
        until("cloudflare") { vm.state.value.cloudflare.config != null }
        vm.saveCloudflare()
        until("the refusal") { vm.state.value.cloudflare.problem != null && !vm.state.value.cloudflare.busy }
        assertEquals("bad token", (vm.state.value.cloudflare.problem as OperatorProblem.Server).text)
        assertFalse(vm.state.value.cloudflare.busy)
    }

    // ---- vault

    @Test fun theVaultLoadsAndTheLockSwitches() {
        var locked = false
        val s = serve { m, p, _ ->
            when {
                m == "GET" && p == "/api/vault" -> ok("""{"locked":$locked,"items":[]}""")
                m == "PUT" && p == "/api/vault/lock" -> { locked = true; ok("{}") }
                m == "GET" && p == "/api/providers" -> ok("[]")
                m == "GET" && p == "/api/secret-requests" -> ok("""{"items":[]}""")
                else -> null
            }
        }
        val vm = vms.make { VaultViewModel(s.sessions()) }
        until("the vault") { vm.state.value.info != null }
        assertFalse(vm.state.value.info!!.locked)
        vm.toggleLock()
        until("locked") { vm.state.value.info?.locked == true }
    }

    @Test fun deletingTheLastMicrosoftAccountInTheVaultAsksByItsLabelNeverItsName() {
        val s = serve { m, p, _ ->
            when {
                m == "GET" && p == "/api/vault" -> ok("""{"items":[{"name":"microsoft-api-2","label":"Microsoft · u2@x.test","kind":"api","has_secret":true}]}""")
                m == "DELETE" && p == "/api/credentials/microsoft-api-2" -> ok("""{"ok":true,"data":{"files":1,"notes":0,"items":2}}""")
                m == "GET" && p == "/api/connectors" -> ok("""[{"id":"outlook_mail","name":"Outlook Mail","item":"microsoft-api"}]""")
                else -> null
            }
        }
        val sessions = s.sessions()
        val vm = vms.make { VaultViewModel(sessions) }
        until("the vault") { vm.state.value.info != null }
        vm.deleteItem("microsoft-api-2") {}
        until("asked") { sessions.forgetOffer.value != null }
        assertEquals("Microsoft · u2@x.test", sessions.forgetOffer.value!!.name)
    }

    @Test fun aRefusedNewLoginShowsTheReasonOnItsPage() {
        val s = serve { m, p, _ ->
            when {
                m == "POST" && p == "/api/vault/logins" -> fail(400, "not a site")
                m == "GET" && p == "/api/vault" -> ok("""{"items":[]}""")
                else -> null
            }
        }
        val vm = vms.make { VaultViewModel(s.sessions()) }
        var made: String? = null
        vm.addLogin("x", "y") { made = it }
        until("the reason") { vm.state.value.addLoginError.isNotEmpty() }
        assertEquals("not a site", vm.state.value.addLoginError)
        assertNull(made)
        vm.clearMessages()
        assertEquals("", vm.state.value.addLoginError)
    }

    // ---- devices

    @Test fun theDevicesPageStartsAPairingWithItsLink() {
        val s = serve { m, p, _ ->
            when {
                m == "GET" && p == "/api/devices" -> ok("""{"devices":[{"id":1,"name":"Pixel"}],"current":1}""")
                m == "POST" && p == "/api/devices/pair" -> ok("""{"code":"c","expires_in":600,"link":"https://example.org/#pair=c"}""")
                else -> null
            }
        }
        val vm = vms.make { DevicesViewModel(s.sessions()) }
        until("devices") { vm.state.value.devices.size == 1 }
        vm.add()
        until("pairing") { vm.state.value.pairing != null }
        assertEquals("https://example.org/#pair=c", vm.state.value.pairing!!.link)
        vm.closePairing()
        assertNull(vm.state.value.pairing)
    }

    @Test fun aPairingWithoutALinkAndARefusedOneAreToldApart() {
        var body = """{"code":"c","expires_in":600}"""
        var refuse = false
        val s = serve { m, p, _ ->
            when {
                m == "GET" && p == "/api/devices" -> ok("""{"devices":[]}""")
                m == "POST" && p == "/api/devices/pair" -> if (refuse) fail(403, "owner only") else ok(body)
                else -> null
            }
        }
        val vm = vms.make { DevicesViewModel(s.sessions()) }
        vm.add()
        until("no link") { vm.state.value.noLinkError }
        refuse = true
        vm.add()
        until("refused") { vm.state.value.error == "owner only" }
        assertFalse(vm.state.value.noLinkError)
    }

    // ---- documents

    private object NoFiles : FilePicker {
        override suspend fun pickImage(maxBytes: Long): PickedImage? = null
        override suspend fun pickFile(types: List<String>): PickedFile? = null
        override suspend fun saveFile(name: String, type: String): SaveTarget? = null
    }

    private class OneFile(private val file: PickedFile?) : FilePicker {
        override suspend fun pickImage(maxBytes: Long): PickedImage? = null
        override suspend fun pickFile(types: List<String>): PickedFile? = file
        override suspend fun saveFile(name: String, type: String): SaveTarget? = null
    }

    @Test fun aPickedFileGoesUpAndTheListIsLoadedAgain() {
        var uploaded = false
        val s = serve { m, p, _ ->
            when {
                m == "GET" && p == "/api/uploads" -> ok(if (uploaded) """[{"path":"uploads/a.pdf","bytes":3}]""" else "[]")
                m == "PUT" && p.startsWith("/api/uploads/") -> { uploaded = true; ok("""{"path":"uploads/a.pdf"}""") }
                else -> null
            }
        }
        val vm = vms.make { DocumentsViewModel(s.sessions(), OneFile(PickedFile("a.pdf", 3, "application/pdf") { "abc".byteInputStream() })) }
        until("empty list") { vm.state.value.docs?.isEmpty() == true }
        vm.upload(listOf("application/pdf"))
        until("uploaded") { vm.state.value.note == DocsNote.Uploaded && vm.state.value.docs?.size == 1 }
        assertFalse(vm.state.value.uploading)
    }

    @Test fun aFileOverWhatAnOldServerTakesIsNeverSent() {
        val s = serve { m, p, _ -> if (m == "GET" && p == "/api/uploads") ok("[]") else null }
        val vm = vms.make { DocumentsViewModel(s.sessions(), OneFile(PickedFile("big.mov", 99_000_001L, "video/quicktime") { "x".byteInputStream() })) }
        until("list") { vm.state.value.docs != null }
        vm.upload(listOf("video/*"))
        until("the note") { vm.state.value.note == DocsNote.TooLarge(99_000_000L) }
        assertFalse(s.requests.any { it.startsWith("PUT") })
        assertNotNull(vm.state.value.docs)
    }
}
