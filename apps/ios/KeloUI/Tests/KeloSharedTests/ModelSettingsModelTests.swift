import Foundation
import Testing
import KeloCore
import KeloShared
import KeloTestSupport
@testable import KeloShared

@MainActor @Suite struct ModelSettingsModelTests {
    private func prefs() -> Prefs { Prefs(defaults: UserDefaults(suiteName: "kelo-test-\(UUID().uuidString)")!) }
    private func make(_ t: RoutedTransport, _ p: Profile = Profile(provider: "a", model: "m1")) -> (ModelSettingsModel, FakeProfileHost) {
        let host = FakeProfileHost(p)
        return (ModelSettingsModel(api: t.api(), cache: memoryCache(), prefs: prefs(), host: host), host)
    }
    private func routes(_ t: RoutedTransport) {
        t.on("GET /api/providers", #"[{"name":"a","display_name":"A"},{"name":"b","display_name":"B"}]"#)
        t.on("GET /api/models") { c, _ in
            let p = c.query.contains("provider=b") ? "b" : "a"
            return (200, #"{"provider":"\#(p)","models":["\#(p)1","\#(p)2"]}"#)
        }
        t.on("GET /api/usage/summary", "{}")
    }

    @Test func startLoadsProvidersAndTheMainList() async {
        let t = RoutedTransport()
        routes(t)
        let (m, host) = make(t, Profile(provider: "a", model: "a1"))
        defer { withExtendedLifetime(host) {} }
        await m.start()
        await m.listsSettled()
        #expect(m.providers.count == 2)
        #expect(m.models?.models == ["a1", "a2"])
        #expect(!m.loadingModels)
    }

    @Test func aListForAProviderPickedAwayFromIsNeverShown() async {
        let t = RoutedTransport()
        let gate = Gate()
        t.on("GET /api/providers", #"[{"name":"a"},{"name":"b"}]"#)
        t.on("GET /api/models") { c, _ in
            if c.query.contains("provider=a") { await gate.wait(); return (200, #"{"provider":"a","models":["a1"]}"#) }
            return (200, #"{"provider":"b","models":["b1"]}"#)
        }
        let (m, host) = make(t, Profile(provider: "a", model: "a1"))
        defer { withExtendedLifetime(host) {} }
        m.loadModels("a")
        _ = await eventually { t.count("GET /api/models") == 1 }
        m.pickProvider("b")
        await m.listsSettled()
        #expect(m.models?.provider == "b")
        await gate.release()
        await m.listsSettled()
        #expect(m.models?.provider == "b")
    }

    @Test func aFailedListShowsTheReasonNotAPreviousProvidersList() async {
        let t = RoutedTransport()
        t.on("GET /api/models", 500, #"{"detail":"x"}"#)
        let (m, host) = make(t)
        defer { withExtendedLifetime(host) {} }
        m.loadModels("a")
        await m.listsSettled()
        #expect(m.models?.error != nil)
        #expect(!m.loadingModels)
    }

    @Test func savingHandsTheProfileToTheHostAndTicks() async {
        let t = RoutedTransport()
        routes(t)
        t.on("PUT /api/profile", #"{"provider":"a","model":"a2"}"#)
        let (m, host) = make(t)
        m.setModel("a2")
        m.save()
        await m.jobs.settled()
        #expect(m.savedTick == 1)
        #expect(host.profile?.model == "a2")
        #expect(!m.saving)
    }

    @Test func aSaveFailureShowsTheReasonAndKeepsThePageOpen() async {
        let t = RoutedTransport()
        t.on("PUT /api/profile", 400, #"{"detail":"bad model"}"#)
        let (m, host) = make(t)
        defer { withExtendedLifetime(host) {} }
        m.save()
        await m.jobs.settled()
        #expect(m.savedTick == 0)
        #expect(!m.err.isEmpty)
    }

    @Test func aKeyFailureShowsItsMessage() async {
        let t = RoutedTransport()
        t.on("PUT /api/providers/a/key", 400, #"{"detail":"bad key"}"#)
        let (m, host) = make(t)
        defer { withExtendedLifetime(host) {} }
        var saved = 0
        m.saveKey("k", saved: { saved += 1 })
        await m.jobs.settled()
        #expect(saved == 0)
        #expect(!m.keyMsg.isEmpty)
    }

    @Test func anAddressWithoutAHostIsRefusedLocally() async {
        let t = RoutedTransport()
        let (m, host) = make(t)
        defer { withExtendedLifetime(host) {} }
        m.saveUrl("", saved: {})
        #expect(!m.urlMsg.isEmpty)
        #expect(t.calls.isEmpty)
    }

    @Test func providerDecodesUserEndpoint() throws {
        let json = #"{"name":"custom-ollama","display_name":"Ollama","user_endpoint":true}"#.data(using: .utf8)!
        let p = try JSONDecoder().decode(ModelProvider.self, from: json)
        #expect(p.userEndpoint)
        let defJson = #"{"name":"anthropic"}"#.data(using: .utf8)!
        let defP = try JSONDecoder().decode(ModelProvider.self, from: defJson)
        #expect(!defP.userEndpoint)
    }

    @Test func addEndpointSendsNameAndBaseUrl() async {
        let t = RoutedTransport()
        routes(t)
        var body: String?
        t.on("POST /api/providers/custom-endpoints") { c, _ in
            body = c.body
            return (201, #"{"id":"custom-home","name":"Home","base_url":"http://192.168.0.10:11434/v1"}"#)
        }
        t.on("GET /api/providers", #"[{"name":"a"},{"name":"custom-home","display_name":"Home","user_endpoint":true}]"#)
        let (m, host) = make(t)
        defer { withExtendedLifetime(host) {} }
        var done = 0
        m.addEndpoint(name: "Home", baseUrl: "http://192.168.0.10:11434/v1", done: { done += 1 })
        await m.jobs.settled()
        #expect(done == 1)
        #expect(body?.contains("Home") == true)
        #expect(body?.contains("http://192.168.0.10:11434/v1") == true)
        #expect(m.provider == "custom-home")
    }

    @Test func deleteInUseEndpointShowsMessage() async {
        let t = RoutedTransport()
        routes(t)
        t.on("DELETE /api/providers/custom-endpoints/custom-home", 409, #"{"code":"in_use","detail":{"code":"in_use"}}"#)
        let (m, host) = make(t)
        defer { withExtendedLifetime(host) {} }
        m.deleteEndpoint("custom-home")
        await m.jobs.settled()
        #expect(m.endpointMsg == L(R.string.endpoint_in_use))
    }
}

@MainActor @Suite struct SignInAndConsentModelTests {
    private func prefs() -> Prefs { Prefs(defaults: UserDefaults(suiteName: "kelo-test-\(UUID().uuidString)")!) }

    @Test func signOutReportsTheOutcomeAndAFailure() async {
        let t = RoutedTransport()
        t.on("DELETE /api/providers/a/login", "{}")
        let m = SignOutModel(api: t.api(), provider: ModelProvider(name: "a"))
        var results = 0
        m.signOut(onResult: { _, _, _ in results += 1 })
        await m.jobs.settled()
        #expect(results == 1)
        #expect(!m.busy)
        t.on("DELETE /api/providers/a/login", 500, #"{"detail":"x"}"#)
        m.signOut(onResult: { _, _, _ in results += 1 })
        await m.jobs.settled()
        #expect(results == 2)
    }

    @Test func consentAgreeRecordsItAndADeclineRunsNo() async {
        let t = RoutedTransport()
        t.on("PUT /api/providers/u/consent", "{}")
        let gate = ConsentGate(api: t.api(), prefs: prefs())
        let p = ModelProvider(name: "u", unofficial: true, consentVersion: 1)
        var yes = 0, no = 0
        gate.request(p, onDecline: { no += 1 }, then: { yes += 1 })
        #expect(gate.asking?.name == "u")
        gate.agree()
        await gate.jobs.settled()
        #expect(yes == 1)
        #expect(gate.accepted.contains("u"))
        let gate2 = ConsentGate(api: t.api(), prefs: prefs())
        gate2.request(p, onDecline: { no += 1 }, then: { yes += 1 })
        gate2.decline()
        #expect(no == 1)
        #expect(yes == 1)
    }

    @Test func aConsentFailureShowsTheErrorAndDoesNotContinue() async {
        let t = RoutedTransport()
        t.on("PUT /api/providers/u/consent", 500, #"{"detail":"x"}"#)
        let gate = ConsentGate(api: t.api(), prefs: prefs())
        var yes = 0
        gate.request(ModelProvider(name: "u", unofficial: true, consentVersion: 1), then: { yes += 1 })
        gate.agree()
        await gate.jobs.settled()
        #expect(yes == 0)
        #expect(gate.error != nil)
    }
}

// Claude / Antigravity download on the model page (brief card 4, I-4 / I-7; review fixes 1-3: the follow ends with the page, the
// confirm does not reopen after an action, consent then start, and the Kotlin twins of the page's tests).
@MainActor @Suite struct CliDownloadPageTests {
    private let readPath = "GET /api/providers/claude/download"
    private let startPath = "POST /api/providers/claude/download"
    private func prefs() -> Prefs { Prefs(defaults: UserDefaults(suiteName: "kelo-test-\(UUID().uuidString)")!) }
    private func make(_ t: RoutedTransport, _ p: Profile = Profile(provider: "a", model: "m1"), poll: Double = 0.01) -> (ModelSettingsModel, FakeProfileHost) {
        let host = FakeProfileHost(p)
        return (ModelSettingsModel(api: t.api(), cache: memoryCache(), prefs: prefs(), host: host, pollSeconds: poll), host)
    }
    /// GET /api/providers: "a" (a plain provider) and "claude" with a download whose state comes from `state(n)` (n = the call's index).
    private func providers(_ t: RoutedTransport, unofficial: Bool = false, _ state: @escaping @Sendable (Int) -> String) {
        t.on("GET /api/providers") { _, n in
            (200, #"[{"name":"a","display_name":"A"},{"name":"claude","display_name":"Claude","configured":false,"unofficial":\#(unofficial),"download":{"state":"\#(state(n))","can_manage":true}}]"#)
        }
    }
    private func models(_ t: RoutedTransport) {
        t.on("GET /api/models") { c, _ in
            let p = c.query.contains("provider=claude") ? "claude" : "a"
            return (200, #"{"provider":"\#(p)","models":["\#(p)1"]}"#)
        }
        t.on("GET /api/usage/summary", "{}")
    }
    private func claude(_ m: ModelSettingsModel) -> ModelProvider? { m.providers.first { $0.name == "claude" } }

    /// A Claude row whose first download is a restart (the server says so): the confirm waits for the work list.
    private func restartingProviders(_ t: RoutedTransport) {
        t.on("GET /api/providers", #"[{"name":"a","display_name":"A"},{"name":"claude","display_name":"Claude","configured":false,"download":{"state":"absent","can_manage":true,"restart":true,"took":412.5}}]"#)
    }

    @Test func theConfirmWaitsForTheWorkList() async {
        let t = RoutedTransport()
        restartingProviders(t)
        models(t)
        let gate = Gate()
        t.on("GET /api/server-update/work") { _, _ in
            await gate.wait()
            return (200, #"{"items":[{"kind":"chat","name":"Ana","state":"running"}],"within":412}"#)
        }
        let (m, host) = make(t)
        defer { withExtendedLifetime(host) {} }
        await m.loadProviders()
        m.askToDownload(claude(m)!)
        #expect(m.askDownload?.name == "claude")
        #expect(!m.downloadConfirmReady)                          // the list is still being read: no dialog yet
        await gate.release()
        #expect(await eventually { m.downloadConfirmReady })
        #expect(m.downloads.work?.look == .loaded([WorkItem(kind: "chat", name: "Ana", state: "running")]))
    }

    @Test func pickingClaudeAsksBeforeAnyDownload() async {
        let t = RoutedTransport()
        providers(t) { _ in "absent" }
        models(t)
        let (m, host) = make(t)
        defer { withExtendedLifetime(host) {} }
        await m.loadProviders()
        m.pickProvider("claude")
        await m.listsSettled()
        #expect(m.askDownload?.name == "claude")
        #expect(t.count("POST /api/providers/claude/download") == 0)
    }

    @Test func pickingANotDownloadedFallbackOrBackgroundAsksToo() async {
        let t = RoutedTransport()
        providers(t) { _ in "absent" }
        models(t)
        let (m, host) = make(t)
        defer { withExtendedLifetime(host) {} }
        await m.loadProviders()
        m.pickFallback("claude")
        #expect(m.askDownload?.name == "claude")
        m.clearAskDownload()
        m.pickFallback("claude")   // the same provider again: nothing to ask
        #expect(m.askDownload == nil)
        m.pickBackground("claude")
        #expect(m.askDownload?.name == "claude")
    }

    @Test func theConfirmOpensOnceWhenThePageOpens() async {
        let t = RoutedTransport()
        providers(t) { _ in "absent" }
        models(t)
        let (m, host) = make(t, Profile(provider: "claude", model: "claude1"))
        defer { withExtendedLifetime(host) {} }
        await m.start()
        #expect(m.askDownload?.name == "claude")
        m.clearAskDownload()
        await m.loadProviders()                 // a reload (after any action) never asks again
        #expect(m.askDownload == nil)
    }

    @Test func aRefusedDownloadDoesNotAskAgainByItself() async {
        let t = RoutedTransport()
        providers(t) { _ in "absent" }
        models(t)
        t.on(startPath, 409, #"{"detail":"busy now"}"#)
        let (m, host) = make(t)
        defer { withExtendedLifetime(host) {} }
        await m.loadProviders()
        m.pickProvider("claude")
        m.clearAskDownload()
        m.startDownload(claude(m)!)
        await m.downloads.jobs.settled()
        #expect(m.askDownload == nil)
        #expect(m.downloads.text(for: "claude") == "busy now")
    }

    /// Review fix 2: after a cancel, a failure and a delete the confirm does not open again either (only a new pick asks).
    @Test func noActionReopensTheConfirm() async {
        // a cancel
        do {
            let t = RoutedTransport()
            providers(t) { _ in "downloading" }
            models(t)
            t.on("DELETE /api/providers/claude/download", 202, #"{"ok":true,"download":{"state":"downloading","can_manage":true}}"#)
            t.on(readPath, #"{"state":"absent","can_manage":true}"#)
            let (m, host) = make(t)
            defer { withExtendedLifetime(host) {} }
            await m.loadProviders()
            m.cancelDownload(claude(m)!)
            await m.downloads.jobs.settled()
            #expect(m.askDownload == nil)
        }
        // a failure: the start is answered, the follow ends at "failed"
        do {
            let t = RoutedTransport()
            providers(t) { _ in "absent" }
            models(t)
            t.on(startPath, 202, #"{"state":"downloading","can_manage":true}"#)
            t.on(readPath, #"{"state":"failed","can_manage":true,"error":"The download did not finish."}"#)
            let (m, host) = make(t)
            defer { withExtendedLifetime(host) {} }
            await m.loadProviders()
            m.startDownload(claude(m)!)
            await m.downloads.jobs.settled()
            #expect(m.askDownload == nil)
        }
        // a delete
        do {
            let t = RoutedTransport()
            providers(t) { _ in "ready" }
            models(t)
            t.on("DELETE /api/providers/claude/download", 202, #"{"ok":true,"download":{"state":"removing","can_manage":true}}"#)
            t.on(readPath, #"{"state":"absent","can_manage":true}"#)
            let (m, host) = make(t)
            defer { withExtendedLifetime(host) {} }
            await m.loadProviders()
            m.deleteDownload(claude(m)!, withLogin: false)
            await m.downloads.jobs.settled()
            #expect(m.askDownload == nil)
        }
    }

    /// Review fix 2 (b): the 428 branch: the agreement is asked, and the download starts again once it is given.
    @Test func aConsentFirstThenTheDownloadStartsAgain() async {
        let t = RoutedTransport()
        providers(t, unofficial: true) { _ in "absent" }
        models(t)
        t.on(startPath) { _, n in
            n == 0 ? (428, #"{"detail":"consent_required:claude"}"#) : (202, #"{"state":"ready","can_manage":true}"#)
        }
        t.on("PUT /api/providers/claude/consent", 200, "{}")
        let (m, host) = make(t)
        defer { withExtendedLifetime(host) {} }
        await m.loadProviders()
        m.startDownload(claude(m)!)
        await m.downloads.jobs.settled()
        #expect(m.gate.asking?.name == "claude")                 // the agreement is asked, nothing started yet
        #expect(t.count(startPath) == 1)
        m.gate.agree()
        await m.gate.jobs.settled()
        await m.downloads.jobs.settled()
        #expect(t.count("PUT /api/providers/claude/consent") == 1)
        #expect(t.count(startPath) == 2)                         // the page started again after the agreement
    }

    /// Review fix 1: the page leaves during a download: the reads stop; the next open follows once, not twice.
    @Test func leavingThePageStopsTheFollowAndReopeningFollowsOnce() async {
        let t = RoutedTransport()
        providers(t) { _ in "downloading" }
        models(t)
        t.on(readPath, #"{"state":"downloading","can_manage":true}"#)
        let (m, host) = make(t, poll: 0.01)
        defer { withExtendedLifetime(host) {} }
        await m.start()
        #expect(await eventually { t.count(readPath) >= 3 })
        #expect(m.downloads.followerCount == 1)
        m.leave()
        let left = t.count(readPath)
        try? await Task.sleep(nanoseconds: 100_000_000)
        #expect(t.count(readPath) <= left + 1)                   // no more polls while the page is gone
        #expect(m.downloads.followerCount == 0)

        await m.start()                                           // the page opens again
        await m.start()
        #expect(await eventually { t.count(readPath) > left + 2 })
        #expect(m.downloads.followerCount == 1)                   // one poller, not one per open
        m.leave()
    }

    @Test func aCancelIsFollowedUntilTheBuildStops() async {
        let t = RoutedTransport()
        providers(t) { n in n == 0 ? "downloading" : "absent" }
        models(t)
        t.on("DELETE /api/providers/claude/download", 202, #"{"ok":true,"download":{"state":"downloading","can_manage":true}}"#)
        t.on(readPath) { _, n in (200, n < 2 ? #"{"state":"downloading","can_manage":true}"# : #"{"state":"absent","can_manage":true}"#) }
        let (m, host) = make(t)
        defer { withExtendedLifetime(host) {} }
        await m.loadProviders()
        m.cancelDownload(claude(m)!)
        await m.downloads.jobs.settled()
        #expect(t.count(readPath) >= 3)
        #expect(claude(m)?.download?.state == "absent")
        #expect(m.downloads.followerCount == 0)
    }

    @Test func aConfirmedDownloadPollsUntilReady() async {
        let t = RoutedTransport()
        providers(t) { n in n == 0 ? "absent" : "ready" }
        models(t)
        t.on(startPath, 202, #"{"state":"downloading","step":"preparing","can_manage":true}"#)
        t.on(readPath) { _, n in (200, n == 0 ? #"{"state":"downloading","step":"building","can_manage":true}"# : #"{"state":"ready","can_manage":true}"#) }
        let (m, host) = make(t)
        defer { withExtendedLifetime(host) {} }
        await m.loadProviders()
        m.startDownload(claude(m)!)
        await m.downloads.jobs.settled()
        #expect(t.count(startPath) == 1)
        #expect(t.count(readPath) >= 2)
        #expect(claude(m)?.download?.state == "ready")
    }

    @Test func aPageOpenedDuringADownloadFollowsIt() async {
        let t = RoutedTransport()
        providers(t) { n in n == 0 ? "downloading" : "ready" }
        models(t)
        t.on(readPath, #"{"state":"ready","can_manage":true}"#)
        let (m, host) = make(t)
        defer { withExtendedLifetime(host) {} }
        await m.start()
        await m.downloads.jobs.settled()
        #expect(t.count(readPath) >= 1)
        #expect(claude(m)?.download?.state == "ready")
    }

    @Test func aDeleteIsFollowedUntilItEnds() async {
        let t = RoutedTransport()
        providers(t) { _ in "absent" }
        models(t)
        t.on("DELETE /api/providers/claude/download", 202, #"{"ok":true,"download":{"state":"removing","can_manage":true}}"#)
        t.on(readPath, #"{"state":"absent","can_manage":true}"#)
        let (m, host) = make(t)
        defer { withExtendedLifetime(host) {} }
        await m.loadProviders()
        m.deleteDownload(claude(m)!, withLogin: false)
        await m.downloads.jobs.settled()
        #expect(t.calls.contains { $0.method == "DELETE" && $0.query.isEmpty })
        #expect(claude(m)?.download?.state == "absent")
    }

    @Test func deletingTheMainModelShowsTheReason() async {
        let t = RoutedTransport()
        providers(t) { _ in "ready" }
        models(t)
        t.on("DELETE /api/providers/claude/download", 409, #"{"detail":"main_model_uses_download"}"#)
        let (m, host) = make(t)
        defer { withExtendedLifetime(host) {} }
        await m.loadProviders()
        m.deleteDownload(claude(m)!, withLogin: false)
        await m.downloads.jobs.settled()
        #expect(m.downloads.text(for: "claude") == L(R.string.cli_download_delete_main))
    }

    /// Kotlin twin saveIsNeverOffWithoutAWord: a changed model that is not downloaded is sent; the server's 409 sentence is shown.
    @Test func saveIsNeverOffWithoutAWord() async {
        let t = RoutedTransport()
        let reason = "Claude is not on your Kelo server yet. Download it first in My -> Model (in the newest Kelo app)."
        providers(t) { _ in "absent" }
        models(t)
        t.on("PUT /api/profile", 409, #"{"detail":"\#(reason)"}"#)
        let (m, host) = make(t, Profile(provider: "a", model: "a1"))
        defer { withExtendedLifetime(host) {} }
        await m.loadProviders()
        m.pickFallback("claude")
        m.clearAskDownload()
        m.save()
        await m.jobs.settled()
        #expect(t.count("PUT /api/profile") == 1)
        #expect(m.err == reason)
        #expect(!m.saving)
    }

    /// Kotlin twin aRefusalFromTheServerShowsItsReasonAsItIs: the page keeps the choice and shows the server's words as they are.
    @Test func aRefusalFromTheServerShowsItsReasonAsItIs() async {
        let t = RoutedTransport()
        let reason = "Claude is not downloaded on your Kelo server yet."
        providers(t) { _ in "ready" }
        models(t)
        t.on("PUT /api/profile", 409, #"{"detail":"\#(reason)"}"#)
        let (m, host) = make(t, Profile(provider: "claude", model: "claude1"))
        defer { withExtendedLifetime(host) {} }
        await m.loadProviders()
        let saved = m.savedTick
        m.save()
        await m.jobs.settled()
        #expect(m.err == reason)
        #expect(m.savedTick == saved)
    }

    @Test func anActionClearsAnOldSaveReason() async {
        let t = RoutedTransport()
        providers(t) { _ in "absent" }
        models(t)
        t.on("PUT /api/profile", 400, #"{"detail":"bad"}"#)
        t.on(startPath, 409, #"{"detail":"no"}"#)
        let (m, host) = make(t)
        defer { withExtendedLifetime(host) {} }
        await m.loadProviders()
        m.save()
        await m.jobs.settled()
        #expect(m.err == "bad")
        m.startDownload(claude(m)!)
        #expect(m.err == "")
    }
}
