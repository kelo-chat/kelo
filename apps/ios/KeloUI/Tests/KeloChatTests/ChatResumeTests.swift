import Testing
import Foundation
import KeloCore
import KeloTestSupport
@testable import KeloShared
@testable import KeloChat

/// The return to the app, and a send whose answer was lost. The server is asked with the send's client id before anything is sent again:
/// a stored message is never sent twice, a reply the server runs is followed, and a send the phone cannot confirm is never offered again.
@Suite(.serialized) struct ChatResumeTests {
    @MainActor private func makeApp(_ route: @escaping @Sendable (String, String, Data?) -> (Int, String)) -> (AppModel, RouteTransport) {
        let t = RouteTransport(route)
        return (makeApp(transport: t), t)
    }

    @MainActor private func makeApp(transport: HTTPTransport) -> AppModel {
        let defaults = UserDefaults(suiteName: "kelo-resume-test-\(UUID().uuidString)")!
        return AppModel(store: MemorySessionStore(Session(serverUrl: "https://kelo.test", token: "tok")), prefs: Prefs(defaults: defaults),
                        transport: transport, cache: ScreenCache(directory: nil, key: { nil }))
    }

    /// A model on the fake server; `losses` POSTs are lost after the server got them (the phone sees no answer). Sends are numbered
    /// "send-id-1", "send-id-2", ... (the injected id).
    @MainActor private func model(_ srv: FakeServer, losses: Int = Int.max, transport: (RouteTransport) -> HTTPTransport = { $0 }) -> (ChatModel, RouteTransport) {
        let t = RouteTransport { m, p, _ in srv.answer(m, p) }
        let app = makeApp(transport: LostAnswerTransport(inner: transport(t), losses: losses))
        let ids = Hits()
        return (ChatModel(app: app, uploader: FakeUploader(), newSendId: { "send-id-\(ids.next())" }), t)
    }

    @MainActor @Test func aKeptReplyIsFollowedOnReturnWhileTheServerRunsIt() async {
        let (app, t) = makeApp { method, path, _ in
            switch (method, path) {
            case ("GET", "/api/profile"): return (200, #"{"agent_name": "Kelo", "provider": "anthropic", "model": "m"}"#)
            case ("GET", "/api/agent/status"): return (200, #"{"busy": true, "running": [{"turn_id": "t1", "source": "chat"}]}"#)
            case ("GET", let p) where p.hasPrefix("/api/turns/t1"):
                return (200, #"{"events": [{"type": "text", "text": "answer"}], "next": 1, "done": true}"#)
            default: return (200, "[]")
            }
        }
        app.cache.put("following", "t1")
        let m = ChatModel(app: app, uploader: FakeUploader())
        m.resumed()
        #expect(await waitUntil { m.busy })
        await m.waitForTurn()
        #expect(!m.busy)
        #expect(t.requests.allSatisfy { !($0.httpMethod == "POST" && $0.url?.path == "/api/turns") })   // followed, never sent
        #expect(!m.reconnecting)
    }

    @MainActor @Test func aKeptReplyThatEndedIsForgottenAndNotReplayed() async {
        let (app, t) = makeApp { method, path, _ in
            switch (method, path) {
            case ("GET", "/api/profile"): return (200, #"{"agent_name": "Kelo", "provider": "anthropic", "model": "m"}"#)
            case ("GET", "/api/agent/status"): return (200, #"{"busy": false, "running": []}"#)
            default: return (200, "[]")
            }
        }
        app.cache.put("following", "t1")
        let m = ChatModel(app: app, uploader: FakeUploader())
        m.resumed()
        #expect(await waitUntil { app.cache.get("following") == "" })
        #expect(!m.busy)
        #expect(t.requests.allSatisfy { !$0.url!.path.hasPrefix("/api/turns/t1") })
    }

    // ---- A1: one id per send; a lost answer is checked with that id; nothing stored is sent twice ----------------------------

    /// Every send carries its own client_message_id in the body.
    @MainActor @Test func everySendCarriesItsOwnClientMessageId() async {
        let srv = FakeServer()
        let (m, t) = model(srv, losses: 0)
        m.send("첫 메시지")
        await m.waitForTurn()
        m.send("둘째 메시지")
        await m.waitForTurn()
        #expect(clientIds(t) == ["send-id-1", "send-id-2"])
    }

    /// The POST was lost and the server has the message with its reply running: the reply is followed; no second turn, no error row.
    @MainActor @Test func aLostAnswerWhoseReplyRunsIsFollowedAndNotSentAgain() async {
        let srv = FakeServer()
        srv.set {
            $0.lookup = (200, FakeServer.storedRunning)
            $0.page = #"[{"id": 6, "role": "user", "content": "안녕"}, {"id": 7, "role": "assistant", "content": "answer"}]"#
        }
        let (m, t) = model(srv)
        m.send("안녕")
        await m.waitForTurn()
        #expect(posts(t).count == 1)
        #expect(t.requests.contains { $0.url!.path.hasPrefix("/api/turns/t1") })
        #expect(errors(m).isEmpty)
        #expect(await waitUntil { m.items.contains { $0.asMsg?.text == "answer" } })
    }

    /// The POST was lost and the server has the message with its reply finished: no row, and the newest page shows both.
    @MainActor @Test func aLostAnswerWhoseReplyAlreadyFinishedShowsNoRowAndReloadsTheNewestPage() async {
        let srv = FakeServer()
        srv.set {
            $0.lookup = (200, FakeServer.storedDone)
            $0.page = #"[{"id": 6, "role": "user", "content": "안녕"}, {"id": 7, "role": "assistant", "content": "answer"}]"#
        }
        let (m, t) = model(srv)
        m.send("안녕")
        #expect(await waitUntil { m.items.contains { $0.asMsg?.text == "answer" } })
        await m.waitForTurn()
        #expect(posts(t).count == 1)
        #expect(!t.requests.contains { $0.url!.path.hasPrefix("/api/turns/t1") })
        #expect(errors(m).isEmpty)
    }

    /// The POST was lost and the server does not have the message: NotSent; 다시 시도 checks again and sends it with the SAME id.
    @MainActor @Test func aNotStoredSendIsNotSentAndTryAgainSendsTheSameIdOnce() async {
        let srv = FakeServer()
        let (m, t) = model(srv, losses: 1)
        m.send("안녕")
        await m.waitForTurn()
        #expect(posts(t).count == 1)
        guard let row = errors(m).first(where: { if case .notSent = $0.e { return true } else { return false } }) else {
            Issue.record("no NotSent row"); return
        }
        m.retry(row.key)
        #expect(await waitUntil { posts(t).count == 2 })
        await m.waitForTurn()
        #expect(clientIds(t) == ["send-id-1", "send-id-1"])
    }

    /// The POST was lost, the server does not have the message, and a chat reply runs: it is followed (no POST), and when it ends the
    /// message is still not stored, so NotSent.
    @MainActor @Test func aNotStoredSendWithAReplyRunningFollowsItAndIsNotSentWhenItEnds() async {
        let srv = FakeServer()
        srv.set { $0.status = FakeServer.runningT9; $0.poll = FakeServer.doneReply }
        let (m, t) = model(srv)
        m.send("안녕")
        await m.waitForTurn()
        #expect(posts(t).count == 1)
        #expect(t.requests.contains { $0.url!.path.hasPrefix("/api/turns/t9") })
        #expect(errors(m).contains { if case .notSent = $0.e { return true } else { return false } })
        #expect(!m.busy)
    }

    /// The server could not say (the lookup fails, or is pending): MaybeSent, no 다시 시도, nothing sent again.
    @MainActor @Test func aLookupThatFailsIsMaybeSentWithNoTryAgain() async {
        let srv = FakeServer()
        srv.set { $0.lookup = (500, #"{"detail": "down"}"#) }
        let (m, t) = model(srv)
        m.send("안녕")
        await m.waitForTurn()
        #expect(posts(t).count == 1)
        guard let row = errors(m).first else { Issue.record("no row"); return }
        #expect(row.e == .maybeSent(LostSend(sendId: "send-id-1", text: "안녕", afterId: 0)))
        #expect(MessageActions.retryText(m.items, key: row.key) == nil)
        m.retry(row.key)
        try? await Task.sleep(nanoseconds: 100_000_000)
        #expect(posts(t).count == 1)
    }

    @MainActor @Test func aPendingSendIsMaybeSentWithNoTryAgain() async {
        let srv = FakeServer()
        srv.set { $0.lookup = (200, FakeServer.pending) }
        let (m, t) = model(srv)
        m.send("안녕")
        await m.waitForTurn()
        #expect(posts(t).count == 1)
        #expect(errors(m).contains { if case .maybeSent = $0.e { return true } else { return false } })
    }

    /// An older server (its lookup is a 404): its recent messages say whether the text arrived after the send.
    @MainActor @Test func anOlderServerFindsTheSendInItsMessagesAndShowsNoRow() async {
        let srv = FakeServer()
        srv.set { $0.lookup = (404, #"{"detail": "Not Found"}"#); $0.page = #"[{"id": 6, "role": "user", "content": "안녕"}]"# }
        let (m, t) = model(srv)
        m.send("안녕")
        await m.waitForTurn()
        #expect(posts(t).count == 1)
        #expect(errors(m).isEmpty)
        #expect(await waitUntil { m.items.contains { $0.asMsg?.text == "안녕" } })
    }

    @MainActor @Test func anOlderServerWithAReplyRunningIsFollowed() async {
        let srv = FakeServer()
        srv.set { $0.lookup = (404, #"{"detail": "Not Found"}"#); $0.page = #"[{"id": 6, "role": "user", "content": "안녕"}]"#; $0.status = FakeServer.runningT1 }
        let (m, t) = model(srv)
        m.send("안녕")
        await m.waitForTurn()
        #expect(posts(t).count == 1)
        #expect(t.requests.contains { $0.url!.path.hasPrefix("/api/turns/t1") })
        #expect(errors(m).isEmpty)
    }

    /// The same text sent BEFORE the send does not count: only a message stored after the send's newest message id does.
    @MainActor @Test func anOlderServerDoesNotCountTheSameTextSentBeforeTheSend() async {
        let srv = FakeServer()
        srv.set {
            $0.lookup = (404, #"{"detail": "Not Found"}"#)
            $0.page = #"[{"id": 3, "role": "user", "content": "안녕"}, {"id": 4, "role": "assistant", "content": "이전 답"}]"#
        }
        let (m, _) = model(srv)
        m.start()
        #expect(await waitUntil { m.loaded })
        m.send("안녕")
        await m.waitForTurn()
        #expect(errors(m).contains { if case .notSent = $0.e { return true } else { return false } })
    }

    /// An older server whose recent messages do not reach back to the send: the answer is unknown, not NotSent.
    @MainActor @Test func anOlderServerThatDoesNotReachTheSendIsMaybeSent() async {
        let srv = FakeServer()
        let page = "[" + (1000..<1100).map { #"{"id": \#($0), "role": "assistant", "content": "x\#($0)"}"# }.joined(separator: ",") + "]"
        srv.set { $0.lookup = (404, #"{"detail": "Not Found"}"#); $0.page = page }
        let (m, _) = model(srv)
        m.send("안녕")
        await m.waitForTurn()
        #expect(errors(m).contains { if case .maybeSent = $0.e { return true } else { return false } })
        #expect(!errors(m).contains { if case .notSent = $0.e { return true } else { return false } })
    }

    @MainActor @Test func anOlderServerWhoseMessagesFailIsMaybeSent() async {
        let srv = FakeServer()
        srv.set { $0.lookup = (404, #"{"detail": "Not Found"}"#); $0.pageStatus = 500 }
        let (m, _) = model(srv)
        m.send("안녕")
        await m.waitForTurn()
        #expect(errors(m).contains { if case .maybeSent = $0.e { return true } else { return false } })
    }

    /// The POST's answer is "again" with an empty id: the server has the message and its reply is over. Nothing is followed; no row.
    @MainActor @Test func anEmptyAnswerToASendEndsAwayWithoutFollowingOrARow() async {
        let srv = FakeServer()
        srv.set { $0.postAnswer = #"{"id": "", "again": true}"#; $0.page = #"[{"id": 6, "role": "user", "content": "안녕"}]"# }
        let (m, t) = model(srv, losses: 0)
        m.send("안녕")
        await m.waitForTurn()
        #expect(posts(t).count == 1)
        #expect(!t.requests.contains { $0.url!.path.hasPrefix("/api/turns/") })
        #expect(errors(m).isEmpty)
        #expect(!m.busy)
    }

    /// The POST's answer is "again" with the id of a reply that runs: that reply is followed like any other.
    @MainActor @Test func anAgainAnswerWithARunningReplyFollowsIt() async {
        let srv = FakeServer()
        srv.set { $0.postAnswer = #"{"id": "t1", "again": true}"#; $0.status = FakeServer.runningT1 }
        let (m, t) = model(srv, losses: 0)
        m.send("안녕")
        await m.waitForTurn()
        #expect(posts(t).count == 1)
        #expect(t.requests.contains { $0.url!.path.hasPrefix("/api/turns/t1") })
    }

    /// 다시 시도 on anything other than a notSent row (here, a failure after a stored message) is a new ask: a new id.
    @MainActor @Test func aRetryOfAnotherErrorIsANewAskWithANewId() async {
        let srv = FakeServer()
        let (m, t) = model(srv, losses: 0)
        m.send("안녕")
        await m.waitForTurn()
        m.showError(.message("boom"))
        guard let row = errors(m).first else { Issue.record("no row"); return }
        m.retry(row.key)
        #expect(await waitUntil { posts(t).count == 2 })
        await m.waitForTurn()
        #expect(clientIds(t) == ["send-id-1", "send-id-2"])
    }

    /// On return, a send that was unsure is checked again: stored -> its row goes and the newest page loads.
    @MainActor @Test func aMaybeSentRowGoesOnReturnWhenTheMessageIsThere() async {
        let srv = FakeServer()
        srv.set { $0.lookup = (500, #"{"detail": "down"}"#) }
        let (m, _) = model(srv)
        m.send("안녕")
        await m.waitForTurn()
        #expect(errors(m).contains { if case .maybeSent = $0.e { return true } else { return false } })
        srv.set {
            $0.lookup = (200, FakeServer.storedDone)
            $0.page = #"[{"id": 6, "role": "user", "content": "안녕"}, {"id": 7, "role": "assistant", "content": "answer"}]"#
        }
        m.resumed()
        #expect(await waitUntil { m.items.contains { $0.asMsg?.text == "answer" } })
        #expect(await waitUntil { errors(m).isEmpty })   // the row goes with the recheck
    }

    /// On return, a send that was unsure and is not stored (nothing running) becomes NotSent.
    @MainActor @Test func aMaybeSentRowBecomesNotSentOnReturnWhenTheMessageIsNotThere() async {
        let srv = FakeServer()
        srv.set { $0.lookup = (500, #"{"detail": "down"}"#) }
        let (m, _) = model(srv)
        m.send("안녕")
        await m.waitForTurn()
        srv.set { $0.lookup = (200, FakeServer.notStored) }
        m.resumed()
        #expect(await waitUntil { errors(m).contains { if case .notSent = $0.e { return true } else { return false } } })
        #expect(!errors(m).contains { if case .maybeSent = $0.e { return true } else { return false } })
    }

    // ---- A2: ask the server before any resend --------------------------------------------------------------------------------

    @MainActor @Test func aResendWhileTheServerRunsTheReplyFollowsItAndSendsNothing() async {
        let srv = FakeServer()
        srv.set { $0.status = FakeServer.runningT1 }
        let (m, t) = model(srv)
        m.resend("안녕", lost: LostSend(sendId: "send-id-9", text: "안녕", afterId: 0))   // 다시 시도 of a message whose answer was lost
        #expect(await waitUntil { t.requests.contains { $0.url!.path.hasPrefix("/api/turns/t1") } })
        await m.waitForTurn()
        #expect(posts(t).isEmpty)   // never a second turn
        #expect(!m.busy)
    }

    @MainActor @Test func aResendWhenTheServerCannotBeAskedSendsNothing() async {
        let srv = FakeServer()
        srv.set { $0.status = "" }   // the status cannot be read
        let (m, t) = model(srv)
        m.resend("안녕", lost: LostSend(sendId: "send-id-9", text: "안녕", afterId: 0))
        #expect(await waitUntil { errors(m).contains { if case .maybeSent = $0.e { return true } else { return false } } })
        #expect(posts(t).isEmpty)
        #expect(!m.busy)
    }

    // ---- the return and the line ------------------------------------------------------------------------------------------------

    @MainActor @Test func aLineTroubleLeavesNoRowAndNoStatusLine() async {
        let t = RouteTransport(replyRoute(status: #"{"busy": false, "running": []}"#) { n in
            n <= 2 ? (503, #"{"detail": "down"}"#) : (200, #"{"events": [{"type": "text", "text": "answer"}], "next": 1, "done": true}"#)
        })
        let app = makeApp(transport: t)
        let m = ChatModel(app: app, uploader: FakeUploader())
        m.send("안녕")
        await m.waitForTurn()
        #expect(!m.reconnecting)   // the line came back well before 15 s: no status line
        #expect(!m.items.contains { if case .notice = $0 { return true } else { return false } })   // nothing written into the conversation
        #expect(!m.items.contains { if case .error = $0 { return true } else { return false } })
        #expect(m.items.contains { if case .msg(let x) = $0, !x.mine { return x.text == "answer" } else { return false } })
    }

    /// Away for 40 s, then back: the 15 s count starts at the return, so the line does not show in the first 15 s on screen.
    @Test func aLineDownWhileAwayShowsOnlyAfterFifteenSecondsOnScreenFromTheReturn() {
        let clock = Ms()
        let line = LineSink(clock: { clock.now })
        line.down()                                    // the line drops at 0 s, while the app is away
        clock.now = 40_000
        line.restart()                                 // back at 40 s
        #expect(!ReconnectRules.showLine(downSince: line.downSince, visible: true, now: 40_000))
        #expect(!ReconnectRules.showLine(downSince: line.downSince, visible: true, now: 54_999))
        #expect(ReconnectRules.showLine(downSince: line.downSince, visible: true, now: 55_000))
    }

    @Test func aLineThatIsBackIsCleared() {
        let line = LineSink(clock: { 0 })
        line.down()
        line.up()
        #expect(line.downSince == nil)
        #expect(!ReconnectRules.showLine(downSince: line.downSince, visible: true, now: 60_000))
    }


    // ---- B2: every failed send keeps its id and is looked up first -----------------------------------------------------------

    /// A 500 after the server stored the message (its reply runs): the phone follows that reply; no second message, no error row.
    @MainActor @Test func aServerErrorAfterTheStoreIsFollowedAndNotSentAgain() async {
        let srv = FakeServer()
        srv.set {
            $0.postStatus = 500
            $0.lookup = (200, FakeServer.storedRunning)
            $0.page = #"[{"id": 6, "role": "user", "content": "안녕"}, {"id": 7, "role": "assistant", "content": "answer"}]"#
        }
        let (m, t) = model(srv, losses: 0)
        m.send("안녕")
        await m.waitForTurn()
        #expect(posts(t).count == 1)
        #expect(t.requests.contains { $0.url!.path.hasPrefix("/api/turns/t1") })
        #expect(errors(m).isEmpty)
    }

    /// A 502 (a tunnel) when the server did not store the message: NotSent with the id; 다시 시도 sends it again with the SAME id, and
    /// the row goes once that send is delivered (B3).
    @MainActor @Test func aGatewayErrorIsNotSentAndTheRetryKeepsTheIdAndLeavesNoRedRow() async {
        let srv = FakeServer()
        srv.set { $0.postStatus = 502 }
        let (m, t) = model(srv, losses: 0)
        m.send("안녕")
        await m.waitForTurn()
        guard let row = errors(m).first(where: { if case .notSent = $0.e { return true } else { return false } }) else {
            Issue.record("no NotSent row"); return
        }
        srv.set { $0.postStatus = 200 }
        m.retry(row.key)
        #expect(await waitUntil { posts(t).count == 2 })
        await m.waitForTurn()
        #expect(clientIds(t) == ["send-id-1", "send-id-1"])
        #expect(errors(m).isEmpty)   // B3: the delivered send's red row is gone
    }

    /// B3 on history: a NotSent row goes when the newest page shows the message (a reload).
    @MainActor @Test func aNotSentRowGoesWhenTheHistoryShowsTheMessage() async {
        let srv = FakeServer()
        let (m, _) = model(srv, losses: 1)
        m.send("안녕")
        await m.waitForTurn()
        #expect(errors(m).contains { if case .notSent = $0.e { return true } else { return false } })
        srv.set { $0.page = #"[{"id": 6, "role": "user", "content": "안녕", "client_message_id": "send-id-1"}]"# }
        try? await m.reloadNow()
        #expect(errors(m).isEmpty)
    }

    // ---- B4: a retry tapped while a reply runs waits for it, then runs ---------------------------------------------------------

    /// A reply of this phone runs (busy) while the red row's 다시 시도 is tapped: the retry waits for the reply, then runs with the same id.
    @MainActor @Test func aRetryTappedWhileBusyRunsAfterTheReply() async {
        let srv = FakeServer()
        let (m, t) = model(srv, losses: 1)
        m.send("안녕")
        await m.waitForTurn()
        guard let row = errors(m).first(where: { if case .notSent = $0.e { return true } else { return false } }) else {
            Issue.record("no NotSent row"); return
        }
        srv.set { $0.status = FakeServer.runningT1; $0.poll = FakeServer.stillRunning }
        #expect(m.followTurn("t1"))
        #expect(await waitUntil { m.busy })
        m.retry(row.key)                                  // tapped while the reply runs
        try? await Task.sleep(nanoseconds: 100_000_000)
        #expect(posts(t).count == 1)                      // not sent yet
        srv.set { $0.status = FakeServer.idle; $0.poll = FakeServer.doneReply }
        #expect(await waitUntil { posts(t).count == 2 })  // runs once the reply is over
        await m.waitForTurn()
        #expect(clientIds(t) == ["send-id-1", "send-id-1"])
        #expect(errors(m).isEmpty)
    }

    /// The owner taps 다시 시도 on a refused send (a 4xx row with the server's words): the same client id as the first attempt, never a new one.
    @MainActor @Test func aRetryOfARefusedSendReusesItsClientId() async {
        let srv = FakeServer()
        srv.set { $0.postStatus = 400 }
        let (m, t) = model(srv, losses: 0)
        m.send("안녕")
        await m.waitForTurn()
        guard let row = errors(m).first(where: { if case .message = $0.e { return true } else { return false } }) else {
            Issue.record("no message row"); return
        }
        srv.set { $0.postStatus = 200 }
        m.retry(row.key)
        #expect(await waitUntil { posts(t).count == 2 })
        await m.waitForTurn()
        #expect(clientIds(t) == ["send-id-1", "send-id-1"])
    }

    // ---- Revision 4 G1: a message stored with no turn started is repeated once by the app (same id); a repeat that fails shows a row ----

    /// The lookup says stored with no turn started: the app repeats the send once with the same client id, and the turn starts.
    @MainActor @Test func aStoredMessageWithoutATurnIsRepeatedOnceWithTheSameIdAndFollowed() async {
        let srv = FakeServer()
        srv.set { $0.lookup = (200, FakeServer.storedNotStarted) }
        let (m, t) = model(srv, losses: 1)
        m.send("안녕")
        #expect(await waitUntil { posts(t).count == 2 })
        await m.waitForTurn()
        #expect(clientIds(t) == ["send-id-1", "send-id-1"])
        #expect(t.requests.contains { $0.url!.path.hasPrefix("/api/turns/t1") })
        #expect(errors(m).isEmpty)
    }

    /// The repeat fails too: a row says the message arrived but the answer could not start; its 다시 시도 sends the same id again.
    @MainActor @Test func aFailedRepeatShowsTheArrivedRowAndRetryKeepsTheId() async {
        let srv = FakeServer()
        srv.set { $0.lookup = (200, FakeServer.storedNotStarted) }
        let (m, t) = model(srv, losses: 2)
        m.send("안녕")
        #expect(await waitUntil { errors(m).contains { if case .notStarted = $0.e { return true } else { return false } } })
        await m.waitForTurn()
        #expect(posts(t).count == 2)   // the repeat was made once; no third send by itself
        guard let row = errors(m).first(where: { if case .notStarted = $0.e { return true } else { return false } }) else {
            Issue.record("no notStarted row"); return
        }
        m.retry(row.key)
        #expect(await waitUntil { posts(t).count == 3 })
        await m.waitForTurn()
        #expect(clientIds(t) == ["send-id-1", "send-id-1", "send-id-1"])
        #expect(errors(m).isEmpty)
    }

    /// The owner's own bubbles with the words "안녕" (R6-2: a retry of a send adds no second bubble).
    @MainActor private func bubbles(_ m: ChatModel) -> Int { m.items.filter { $0.asMsg?.mine == true && $0.asMsg?.text == "안녕" }.count }

    /// R6-2: a send that did not reach the server keeps its bubble above its row; its 다시 시도 adds no second bubble.
    @MainActor @Test func aRetryOfANotSentSendAddsNoBubble() async {
        let srv = FakeServer()
        let (m, t) = model(srv, losses: 1)
        m.send("안녕")
        await m.waitForTurn()
        guard errors(m).contains(where: { if case .notSent = $0.e { return true } else { return false } }) else {
            Issue.record("no NotSent row"); return
        }
        #expect(bubbles(m) == 1)
        guard let row = errors(m).first(where: { if case .notSent = $0.e { return true } else { return false } }) else { return }
        m.retry(row.key)
        #expect(await waitUntil { posts(t).count == 2 })   // judged at the retry's start (the reply's end reloads the list)
        #expect(bubbles(m) == 1, "a retry of a not-sent send adds no bubble")
        await m.waitForTurn()
    }

    /// R6-2: a refused send (4xx) keeps its bubble with its row; the row's 다시 시도 adds no second bubble.
    @MainActor @Test func aRetryOfARefusedSendAddsNoBubble() async {
        let srv = FakeServer()
        srv.set { $0.postStatus = 400 }
        let (m, t) = model(srv, losses: 0)
        m.send("안녕")
        await m.waitForTurn()
        #expect(bubbles(m) == 1)
        guard let row = errors(m).first(where: { if case .message = $0.e { return true } else { return false } }) else {
            Issue.record("no refusal row"); return
        }
        srv.set { $0.postStatus = 200 }
        m.retry(row.key)
        #expect(await waitUntil { posts(t).count == 2 })   // judged at the retry's start (the reply's end reloads the list)
        #expect(bubbles(m) == 1, "a retry of a refused send adds no bubble")
        await m.waitForTurn()
    }

    /// H1 (Revision 5): a reload of a page that holds the stored message keeps the "arrived, answer could not start" row and its pending
    /// entry (Kotlin: keepSendRows exempts StoredNoReply). Without that, the reload forgot the send: no reply, no row, no retry.
    @MainActor @Test func aReloadOfAPageWithTheStoredMessageKeepsTheNotStartedRowAndItsPendingEntry() async {
        let srv = FakeServer()
        srv.set {
            $0.lookup = (200, FakeServer.storedNotStarted)
            $0.page = #"[{"id": 6, "role": "user", "content": "안녕", "client_message_id": "send-id-1"}]"#
        }
        let (m, t) = model(srv, losses: 2)
        m.send("안녕")
        #expect(await waitUntil { errors(m).contains { if case .notStarted = $0.e { return true } else { return false } } })
        await m.waitForTurn()
        #expect(posts(t).count == 2)
        try? await m.reloadNow()
        #expect(errors(m).contains { if case .notStarted = $0.e { return true } else { return false } })
        #expect(m.pendingNow().contains { $0.sendId == "send-id-1" })
        guard let row = errors(m).first(where: { if case .notStarted = $0.e { return true } else { return false } }) else {
            Issue.record("the row went with the reload"); return
        }
        m.retry(row.key)
        #expect(await waitUntil { posts(t).count == 3 })
        await m.waitForTurn()
        #expect(clientIds(t) == ["send-id-1", "send-id-1", "send-id-1"])
        #expect(errors(m).isEmpty)
    }

    /// After a restart a kept send whose message is stored with no turn is repeated once with its own id (no second message).
    @MainActor @Test func aKeptSendStoredWithoutATurnIsRepeatedOnTheNextStart() async {
        let srv = FakeServer()
        srv.set { $0.lookup = (200, FakeServer.storedNotStarted) }
        let t = RouteTransport { m, p, _ in srv.answer(m, p) }
        let app = makeApp(transport: t)
        app.cache.put("pendingSends", [LostSend(sendId: "send-id-7", text: "안녕", afterId: 0)])
        let m = ChatModel(app: app, uploader: FakeUploader(), newSendId: { "send-id-new" })
        m.resumed()
        #expect(await waitUntil { posts(t).count == 1 })
        await m.waitForTurn()
        #expect(clientIds(t) == ["send-id-7"])
    }

    // ---- Revision 4 low: a cancelled send forgets its pending entry --------------------------------------------------------------

    /// Stop before the answer of the send: the send is cancelled and its pending entry goes (Kotlin: the cancelled send is forgotten).
    @MainActor @Test func aCancelledSendForgetsItsPendingEntry() async {
        let srv = FakeServer()
        let t = RouteTransport { m, p, _ in srv.answer(m, p) }
        let app = makeApp(transport: SlowPostTransport(inner: t, postDelay: 300_000_000))
        let m = ChatModel(app: app, uploader: FakeUploader(), newSendId: { "send-id-1" })
        m.send("안녕")
        #expect(await waitUntil { m.busy })
        try? await Task.sleep(nanoseconds: 50_000_000)
        m.stop()
        await m.waitForTurn()
        #expect(m.pendingNow().isEmpty)
    }

    // ---- Revision 3: a red row is matched by its client id only; pending entries follow Kotlin --------------------------------------

    /// An earlier "ok" the server delivered (another client id) does not clear this send's red row, though the text is the same.
    @MainActor @Test func aRedRowIsNotClearedByAnIdenticalTextOfAnotherSend() async {
        let srv = FakeServer()
        srv.set { $0.page = #"[{"id": 6, "role": "user", "content": "ok", "client_message_id": "send-id-0"}]"# }
        let (m, _) = model(srv, losses: 1)
        m.send("ok")
        await m.waitForTurn()
        #expect(errors(m).contains { if case .notSent(let l) = $0.e { return l.sendId == "send-id-1" } else { return false } })
        try? await m.reloadNow()
        #expect(errors(m).contains { if case .notSent(let l) = $0.e { return l.sendId == "send-id-1" } else { return false } })
    }

    /// An older server whose messages carry no client id: the row is not matched by text, so it stays (the lookup decides later).
    @MainActor @Test func aRedRowStaysWhenTheServerReturnsNoClientIds() async {
        let srv = FakeServer()
        srv.set { $0.page = #"[{"id": 6, "role": "user", "content": "ok"}]"# }
        let (m, _) = model(srv, losses: 1)
        m.send("ok")
        await m.waitForTurn()
        try? await m.reloadNow()
        #expect(errors(m).contains { if case .notSent = $0.e { return true } else { return false } })
    }

    /// A resend whose answer is lost too keeps the send's pending entry (it is checked again on the next start).
    @MainActor @Test func aResendThatFailsKeepsItsPendingEntry() async {
        let srv = FakeServer()
        let (m, t) = model(srv, losses: 2)
        m.send("안녕")
        await m.waitForTurn()
        guard let row = errors(m).first(where: { if case .notSent = $0.e { return true } else { return false } }) else {
            Issue.record("no NotSent row"); return
        }
        m.retry(row.key)
        #expect(await waitUntil { posts(t).count == 2 })   // the resend's own POST (lost too)
        await m.waitForTurn()
        #expect(m.pendingNow().contains { $0.sendId == "send-id-1" })
    }

    /// A definite refusal (a 4xx) forgets its pending entry (Kotlin: pendingForget), so nothing checks or sends it again after a restart;
    /// the refused row keeps its client id: a tapped 다시 시도 on it still sends with the same id.
    @MainActor @Test func aRefusalForgetsItsPendingEntryAndARestartNeitherChecksItNorShowsASecondRow() async {
        let srv = FakeServer()
        srv.set { $0.postStatus = 400 }
        let t = RouteTransport { m, p, _ in srv.answer(m, p) }
        let app = makeApp(transport: t)
        let m = ChatModel(app: app, uploader: FakeUploader(), newSendId: { "send-id-1" })
        m.send("안녕")
        await m.waitForTurn()
        #expect(errors(m).count == 1)
        #expect(m.pendingNow().isEmpty)
        let lookupsBefore = t.requests.filter { $0.url!.path.hasPrefix("/api/messages/by-client-id") }.count
        let again = ChatModel(app: app, uploader: FakeUploader(), newSendId: { "send-id-2" })   // the app restarted
        again.resumed()
        try? await Task.sleep(nanoseconds: 300_000_000)
        #expect(errors(again).isEmpty)
        #expect(t.requests.filter { $0.url!.path.hasPrefix("/api/messages/by-client-id") }.count == lookupsBefore)
        // the refused row of this session still retries with its own id
        srv.set { $0.postStatus = 200 }
        guard let row = errors(m).first else { Issue.record("no refusal row"); return }
        m.retry(row.key)
        #expect(await waitUntil { posts(t).count == 2 })
        await m.waitForTurn()
        #expect(clientIds(t) == ["send-id-1", "send-id-1"])
    }

    /// A successful 다시 시도 of a refused row takes the refusal row away with the send.
    @MainActor @Test func aSuccessfulRetryOfARefusedRowLeavesNoRefusalRow() async {
        let srv = FakeServer()
        srv.set { $0.postStatus = 400 }
        let (m, t) = model(srv, losses: 0)
        m.send("안녕")
        await m.waitForTurn()
        guard let row = errors(m).first(where: { if case .message = $0.e { return true } else { return false } }) else {
            Issue.record("no refusal row"); return
        }
        srv.set { $0.postStatus = 200 }
        m.retry(row.key)
        #expect(await waitUntil { posts(t).count == 2 })
        await m.waitForTurn()
        #expect(errors(m).isEmpty)
    }

    /// 다시 시도 tapped twice on the same refused row while a reply runs: it runs once, after the reply (the same tap is not kept twice).
    @MainActor @Test func aRetryTappedTwiceWhileBusyRunsOnceAfterTheReply() async {
        let srv = FakeServer()
        srv.set { $0.postStatus = 400 }
        let (m, t) = model(srv, losses: 0)
        m.send("A")
        await m.waitForTurn()
        guard let row = errors(m).first(where: { if case .message = $0.e { return true } else { return false } }) else {
            Issue.record("no refusal row"); return
        }
        srv.set { $0.postStatus = 200; $0.status = FakeServer.runningT1; $0.poll = FakeServer.stillRunning }
        #expect(m.followTurn("t1"))
        #expect(await waitUntil { m.busy })
        m.retry(row.key)
        m.retry(row.key)
        try? await Task.sleep(nanoseconds: 100_000_000)
        #expect(posts(t).count == 1)
        srv.set { $0.status = FakeServer.idle; $0.poll = FakeServer.doneReply }
        #expect(await waitUntil { posts(t).count == 2 })
        try? await Task.sleep(nanoseconds: 200_000_000)
        #expect(posts(t).count == 2)
        await m.waitForTurn()
        #expect(clientIds(t) == ["send-id-1", "send-id-1"])
    }

    /// Clearing the chat's history clears the pending sends kept on the phone.
    @MainActor @Test func clearingTheHistoryClearsThePendingSends() async {
        let srv = FakeServer()
        let (m, _) = model(srv, losses: 1)
        m.send("안녕")
        await m.waitForTurn()
        #expect(!m.pendingNow().isEmpty)
        m.forgetHistory()
        #expect(m.pendingNow().isEmpty)
    }

    /// 507 (storage full) is a failure that may have reached the server, like the other server errors: the send is looked up.
    @MainActor @Test func aStorageFullSendIsLookedUpLikeAServerError() async {
        let srv = FakeServer()
        srv.set {
            $0.postStatus = 507
            $0.lookup = (200, FakeServer.storedRunning)
            $0.page = #"[{"id": 6, "role": "user", "content": "안녕"}, {"id": 7, "role": "assistant", "content": "answer"}]"#
        }
        let (m, t) = model(srv, losses: 0)
        m.send("안녕")
        await m.waitForTurn()
        #expect(posts(t).count == 1)
        #expect(t.requests.contains { $0.url!.path.hasPrefix("/api/turns/t1") })
        #expect(errors(m).isEmpty)
    }

    // ---- should-fix: a resend keeps what the first send carried; a pending send survives a kill ---------------------------------

    @MainActor @Test func aResendKeepsTheFilesAndTheAnswersOfTheFirstSend() async {
        let srv = FakeServer()
        let (m, t) = model(srv, losses: 1)
        let file = try! JSONDecoder().decode(MessageFile.self, from: Data(#"{"name": "a.png", "path": "uploads/a.png", "kind": "image", "mime": "image/png", "size": 1, "url": ""}"#.utf8))
        m.start("안녕", fromComposer: false, tookAttachments: false, answers: [ReplyAnswer(1, "예")], secrets: nil,
                files: [file], autoText: true)
        await m.waitForTurn()
        guard let row = errors(m).first(where: { if case .notSent = $0.e { return true } else { return false } }) else {
            Issue.record("no NotSent row"); return
        }
        m.retry(row.key)
        #expect(await waitUntil { posts(t).count == 2 })
        await m.waitForTurn()
        let again = posts(t).last.flatMap { $0.httpBody }.flatMap { try? JSON.parse($0) }
        #expect(again?["attachments"]?.arrayValue?.first?["path"]?.text == "uploads/a.png")
        #expect(again?["answers"]?.arrayValue?.first?["value"]?.text == "예")
        #expect(again?["auto_text"]?.boolValue == true)
    }

    /// A send whose app was killed before its answer: the next start asks the server with its id; not stored -> NotSent row.
    @MainActor @Test func aPendingSendFromBeforeTheKillIsCheckedOnTheNextStart() async {
        let srv = FakeServer()
        let t = RouteTransport { m, p, _ in srv.answer(m, p) }
        let app = makeApp(transport: t)
        app.cache.put("pendingSends", [LostSend(sendId: "send-id-7", text: "안녕", afterId: 0)])
        let m = ChatModel(app: app, uploader: FakeUploader(), newSendId: { "send-id-new" })
        m.resumed()
        #expect(await waitUntil { errors(m).contains { if case .notSent(let l) = $0.e { return l.sendId == "send-id-7" } else { return false } } })
        #expect(posts(t).isEmpty)   // nothing is sent by the check
    }

    // ---- low items ---------------------------------------------------------------------------------------------------------------

    /// While a reply is written, the news check still brings in a stored message that is not part of the reply, before the live rows.
    @MainActor @Test func aNewsMessageWhileAReplyRunsComesInBeforeTheLiveRows() async {
        let srv = FakeServer()
        srv.set { $0.poll = FakeServer.stillRunning }
        let (m, _) = model(srv, transport: { SlowPollTransport(inner: $0) })
        m.send("안녕")
        #expect(await waitUntil { m.busy })
        srv.set { $0.page = #"[{"id": 9, "role": "assistant", "content": "작업이 끝났어요"}]"# }
        await m.checkForNews()
        let texts = m.items.compactMap { $0.asMsg?.text }
        #expect(texts.firstIndex(of: "작업이 끝났어요") ?? 99 < texts.firstIndex(of: "안녕") ?? -1)
        m.stop()
        await m.waitForTurn()
    }
}

// ---- helpers ---------------------------------------------------------------------------------------------------------------------

/// The fake server of these tests: what it answers now (a test changes it between steps), and what it has been asked.
final class FakeServer: @unchecked Sendable {
    static let profile = #"{"agent_name": "Kelo", "provider": "anthropic", "model": "m"}"#
    static let idle = #"{"busy": false, "running": []}"#
    static let runningT1 = #"{"busy": true, "running": [{"turn_id": "t1", "source": "chat"}]}"#
    static let runningT9 = #"{"busy": true, "running": [{"turn_id": "t9", "source": "chat"}]}"#
    static let notStored = #"{"stored": false, "pending": false, "message_id": null, "turn_id": "", "state": ""}"#
    static let pending = #"{"stored": false, "pending": true, "message_id": null, "turn_id": "", "state": ""}"#
    static let storedDone = #"{"stored": true, "pending": false, "message_id": 6, "turn_id": "", "state": "done"}"#
    static let storedRunning = #"{"stored": true, "pending": false, "message_id": 6, "turn_id": "t1", "state": "running"}"#
    static let storedNotStarted = #"{"stored": true, "pending": false, "message_id": 6, "turn_id": "", "state": "not_started"}"#
    static let doneReply = #"{"events": [{"type": "text", "text": "answer"}], "next": 1, "done": true}"#
    static let stillRunning = #"{"events": [], "next": 0, "done": false}"#

    struct State {
        var lookup: (status: Int, body: String) = (200, FakeServer.notStored)
        var status = FakeServer.idle
        var page = "[]"
        var pageStatus = 200
        var postAnswer = #"{"id": "t1"}"#
        var poll = FakeServer.doneReply
        var postStatus = 200
    }

    private let lock = NSLock()
    private var st = State()

    func set(_ f: (inout State) -> Void) { lock.withLock { f(&st) } }

    func answer(_ method: String, _ path: String) -> (Int, String) {
        lock.withLock { () -> (Int, String) in
            if path == "/api/profile" { return (200, FakeServer.profile) }
            if method == "POST" && path == "/api/turns" { return st.postStatus == 200 ? (200, st.postAnswer) : (st.postStatus, #"{"detail": "gateway"}"#) }
            if path == "/api/agent/status" { return st.status.isEmpty ? (500, #"{"detail": "down"}"#) : (200, st.status) }
            if path.hasPrefix("/api/messages/by-client-id/") { return st.lookup }
            if path.hasPrefix("/api/messages?") { return st.pageStatus == 200 ? (200, st.page) : (st.pageStatus, #"{"detail": "down"}"#) }
            if path.hasPrefix("/api/turns/") { return (200, st.poll) }
            return (200, "[]")
        }
    }
}

/// A clock the test moves by hand (milliseconds).
final class Ms: @unchecked Sendable {
    var now: Int64 = 0
}

/// A POST whose answer is lost after the server got it (`inner` records it): the phone sees no answer at all, for the first `losses` POSTs.
final class LostAnswerTransport: HTTPTransport, @unchecked Sendable {
    let inner: HTTPTransport
    private let lock = NSLock()
    private var left: Int

    init(inner: HTTPTransport, losses: Int = Int.max) {
        self.inner = inner
        self.left = losses
    }

    func send(_ request: URLRequest) async throws -> (Int, Data) {
        let r = try await inner.send(request)
        if request.httpMethod == "POST" && request.url?.path == "/api/turns" {
            let lost = lock.withLock { () -> Bool in
                guard left > 0 else { return false }
                left -= 1
                return true
            }
            if lost { throw URLError(.networkConnectionLost) }
        }
        return r
    }

    func stream(_ request: URLRequest) async throws -> (Int, AsyncThrowingStream<UInt8, Error>) {
        try await inner.stream(request)
    }
}

/// A POST that takes a moment before it goes out (a send the owner stops before its answer).
final class SlowPostTransport: HTTPTransport, @unchecked Sendable {
    let inner: HTTPTransport
    let postDelay: UInt64
    init(inner: HTTPTransport, postDelay: UInt64) { self.inner = inner; self.postDelay = postDelay }

    func send(_ request: URLRequest) async throws -> (Int, Data) {
        if request.httpMethod == "POST", request.url?.path == "/api/turns" { try await Task.sleep(nanoseconds: postDelay) }
        return try await inner.send(request)
    }

    func stream(_ request: URLRequest) async throws -> (Int, AsyncThrowingStream<UInt8, Error>) {
        try await inner.stream(request)
    }
}

/// Each turn poll takes a moment, so a reply stays on screen while a test looks at the list.
final class SlowPollTransport: HTTPTransport, @unchecked Sendable {
    let inner: HTTPTransport
    init(inner: HTTPTransport) { self.inner = inner }

    func send(_ request: URLRequest) async throws -> (Int, Data) {
        if request.httpMethod == "GET", request.url?.path.hasPrefix("/api/turns/") == true {
            try await Task.sleep(nanoseconds: 20_000_000)
        }
        return try await inner.send(request)
    }

    func stream(_ request: URLRequest) async throws -> (Int, AsyncThrowingStream<UInt8, Error>) {
        try await inner.stream(request)
    }
}

/// The POSTs to start a reply, in the order sent (lost ones included).
private func posts(_ t: RouteTransport) -> [URLRequest] {
    t.requests.filter { $0.httpMethod == "POST" && $0.url?.path == "/api/turns" }
}

/// The client_message_id each POST carried.
private func clientIds(_ t: RouteTransport) -> [String?] {
    posts(t).map { r -> String? in
        guard let body = r.httpBody, let j = try? JSON.parse(body) else { return nil }
        return j["client_message_id"]?.text
    }
}

/// The error rows of the list: their key and the error.
@MainActor private func errors(_ m: ChatModel) -> [(key: String, e: ChatError)] {
    m.items.compactMap { item -> (key: String, e: ChatError)? in
        if case .error(let k, let e) = item { return (k, e) }
        return nil
    }
}

/// The server's answers for a reply that runs and ends: the profile, the status, the turn (a route, for the tests that do not change it).
private func replyRoute(status: String, messages: String = "[]", poll: @escaping @Sendable (Int) -> (Int, String) = { _ in (200, #"{"events": [{"type": "text", "text": "answer"}], "next": 1, "done": true}"#) }) -> @Sendable (String, String, Data?) -> (Int, String) {
    let hits = Hits()
    return { method, path, _ in
        switch (method, path) {
        case ("GET", "/api/profile"): return (200, #"{"agent_name": "Kelo", "provider": "anthropic", "model": "m"}"#)
        case ("POST", "/api/turns"): return (200, #"{"id": "t1"}"#)
        case ("GET", "/api/agent/status"): return (200, status)
        case ("GET", "/api/messages?limit=1"): return (200, messages)
        case ("GET", let p) where p.hasPrefix("/api/turns/t1"): return poll(hits.next())
        default: return (200, "[]")
        }
    }
}

/// A counter the route closure can share (the route runs on the transport's tasks).
final class Hits: @unchecked Sendable {
    private let lock = NSLock()
    private var n = 0
    func next() -> Int { lock.withLock { n += 1; return n } }
}

/// Polls a condition for a short while (the view model's work runs on its own tasks).
@MainActor private func waitUntil(_ cond: @MainActor () -> Bool) async -> Bool {
    for _ in 0..<300 {
        if cond() { return true }
        try? await Task.sleep(nanoseconds: 10_000_000)
    }
    return cond()
}

// ---- a reload that waits for the server's views while the owner sends ------------------------------------------------------------

/// Holds GET /api/chat/views (after saying it arrived) until the test lets it go; everything else goes straight through.
final class HoldViewsTransport: HTTPTransport, @unchecked Sendable {
    let inner: HTTPTransport
    let arrived: Gate
    let release: Gate
    init(inner: HTTPTransport, arrived: Gate, release: Gate) { self.inner = inner; self.arrived = arrived; self.release = release }

    func send(_ request: URLRequest) async throws -> (Int, Data) {
        if request.url?.path == "/api/chat/views" { await arrived.release(); await release.wait() }
        return try await inner.send(request)
    }

    func stream(_ request: URLRequest) async throws -> (Int, AsyncThrowingStream<UInt8, Error>) { try await inner.stream(request) }
}

extension ChatResumeTests {
    /// The views answer is held until the send has started, then let go: the send's bubble (it has no stored id yet) is still on
    /// screen when the reload ends. Nothing sleeps or times out: the gates are the only waits.
    @MainActor @Test func aSendStartedWhileAReloadWaitsForTheViewsKeepsItsBubble() async {
        let srv = FakeServer()
        srv.set { $0.poll = FakeServer.stillRunning }   // the reply keeps running
        let arrived = Gate(), release = Gate()
        let (m, _) = model(srv, losses: 0, transport: { HoldViewsTransport(inner: $0, arrived: arrived, release: release) })
        let reload = Task { try? await m.reloadNow() }
        await arrived.wait()   // the reload has the messages and waits for the views
        m.send("안녕")
        #expect(m.busy)
        #expect(m.items.filter { $0.asMsg?.mine == true && $0.asMsg?.text == "안녕" }.count == 1)
        await release.release()
        await reload.value
        #expect(m.items.filter { $0.asMsg?.mine == true && $0.asMsg?.text == "안녕" }.count == 1)
        srv.set { $0.poll = FakeServer.doneReply }
        await m.waitForTurn()
    }
}
