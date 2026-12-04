import Foundation
import KeloCore

/// Whether the app is on screen, read from any thread (the follower asks it on its own task). The shell sets it from the scene phase.
final class VisibleFlag: @unchecked Sendable {
    private let lock = NSLock()
    private var on = true
    var value: Bool { lock.withLock { on } }
    func set(_ v: Bool) { lock.withLock { on = v } }
}

/// The line of the reply being followed: when it went down (ms), cleared when it is back (Android ChatTurns.LineWatch). Its count is
/// watched time only: `restart` when the app is on screen again, so a line that was down while the app was away does not show at once.
final class LineSink: @unchecked Sendable {
    private let lock = NSLock()
    private var since: Int64?
    private let clock: @Sendable () -> Int64

    init(clock: @escaping @Sendable () -> Int64 = { LineSink.nowMs() }) { self.clock = clock }

    static func nowMs() -> Int64 { Int64(Date().timeIntervalSince1970 * 1000) }
    var downSince: Int64? { lock.withLock { since } }
    func down() { let now = clock(); lock.withLock { if since == nil { since = now } } }
    func up() { lock.withLock { since = nil } }
    /// The count starts again (the app came back, or is on screen again) while the line is down.
    func restart() { let now = clock(); lock.withLock { if since != nil { since = now } } }
}

/// What the server says about a send whose answer was lost (`checkSend`): stored, or not, with the chat reply that runs now (nil when
/// none runs), or unknown (the server could not say; nothing is sent then).
enum SendCheck: Equatable {
    case stored(turnId: String?)
    case notStored(turnId: String?)
    /// Stored, and no turn was ever started for it (a failure between the store and the start): the app repeats the send once, with its id.
    case notStarted
    case unknown
}

/// The reconnect line, the return to the app, and a send whose answer was lost (Android ChatTurns / ChatViewModel.resumed, SendCheck).
extension ChatModel {
    func setVisible(_ on: Bool) {
        visibleFlag.set(on)
        if on { followedLine?.restart() }   // on screen again: the line's count starts now
    }

    /// The one entry for "the user is back" (a return to the app or the window, a tapped notification): the follower wakes (a backoff
    /// ends, a stale socket is reopened), the newest-message check runs at once, a reply this phone started that the server still runs
    /// is picked up again, and a send the phone was unsure of is checked again. Nothing is sent here.
    public func resumed() {
        followedLine?.restart()
        wakeSignal.wake()
        Task { [weak self] in
            await self?.checkForNews()
            await self?.reattach()
            await self?.recheckMaybeSent()
            await self?.checkPendingSends()
        }
    }

    // ---- pending sends: kept until the server has the message, so a kill before its answer is checked on the next start ---------------

    func pendingNow() -> [LostSend] { app.cache.get("pendingSends", as: [LostSend].self) ?? [] }

    func rememberPending(_ s: LostSend) {
        var list = pendingNow().filter { $0.sendId != s.sendId }
        list.append(s)
        app.cache.put("pendingSends", list)
    }

    func forgetPending(_ sendId: String) {
        let list = pendingNow()
        let kept = list.filter { $0.sendId != sendId }
        if kept.count != list.count { app.cache.put("pendingSends", kept) }
    }

    /// The send a red row belongs to: a not-sent or may-be-sent row, or a refusal (its send is kept for 다시 시도). Nil for other rows.
    func rowSendId(_ item: ChatItem) -> String? {
        guard case .error(let key, let e) = item else { return nil }
        switch e {
        case .notSent(let l), .maybeSent(let l), .notStarted(let l): return l.sendId
        default: return refusedSends[key]?.sendId
        }
    }

    /// The row that says the stored message's answer could not start (ChatError.notStarted).
    func isNotStartedRow(_ item: ChatItem) -> Bool {
        if case .error(_, .notStarted) = item { return true }
        return false
    }

    /// The red rows of [sendId] go (the send is being sent again, or it is delivered). The pending entry is not touched here.
    func dropRows(_ sendId: String) {
        let gone = items.filter { rowSendId($0) == sendId }
        items.removeAll { rowSendId($0) == sendId }
        for row in gone { refusedSends[row.key] = nil }
    }

    /// The send is delivered: its red rows go and its pending entry is forgotten (Kotlin: pendingForget with the delivery).
    func deliver(_ sendId: String) {
        dropRows(sendId)
        forgetPending(sendId)
    }

    /// Red rows whose send the newest page shows as delivered: the owner's message carries the send's client id. Matched by that id
    /// only, never by the text (two sends of the same words are two messages). An older server sends no id: the rows stay.
    /// A row that says the answer could not start is not a delivered send: it stays with its pending entry until the answer starts
    /// (Kotlin: ChatHistory.keepSendRows exempts StoredNoReply the same way), so its 다시 시도 is still there after a reload.
    func dropDelivered(_ ms: [ChatMessage]) {
        let sendIds = Set(items.filter { !isNotStartedRow($0) }.compactMap { rowSendId($0) })
        for sendId in sendIds where ms.contains(where: { $0.role == "user" && $0.clientMessageId == sendId }) {
            deliver(sendId)
        }
    }

    /// Whether a failed send may have reached the server (no answer, a server error, a timeout, a rate limit, storage full): it is looked up.
    static func mayHaveArrived(_ e: ApiError) -> Bool { e.isTransient || e.status == ApiError.insufficientStorage }

    /// The sends kept from before (the app was killed before their answer) are asked about on return: a stored one goes (its reply is
    /// followed when it runs), a send the server does not have shows NotSent, an unknown answer shows MaybeSent. Sends nothing.
    func checkPendingSends() async {
        guard !busy, let api = api() else { return }
        for stored in pendingNow() {
            var lost = stored
            lost.bubbleKey = nil   // kept from an earlier launch: its bubble is not on screen here, so the key of this launch is made anew
            guard !busy else { return }
            if items.contains(where: { rowSendId($0) == lost.sendId }) { continue }   // its row (or refusal) is on screen already
            switch await checkSend(api: api, lost) {
            case .stored(let turn?):
                deliver(lost.sendId)
                _ = followTurn(turn, lost: lost)
            case .stored(nil):
                deliver(lost.sendId)
                try? await reloadNow()
            case .notStored:
                addError(.notSent(lost))
            case .notStarted:
                startRepeat(lost)   // stored with no turn: the send is repeated once with its id
            case .unknown:
                addError(.maybeSent(lost))
            }
        }
    }

    /// Picks up the reply this phone started (kept by its id) after the app was killed: followed again only while the server runs it.
    func reattach() async {
        let kept: String? = app.cache.get("following")
        guard !busy, let id = kept, !id.isEmpty, let api = api() else { return }
        guard let running = await runningTurns(api: api) else { return }
        if running.contains(where: { $0.id == id }) { followTurn(id) } else { app.cache.put("following", "") }
    }

    /// The turns the server runs now (GET /api/agent/status, "running"): id and source. Nil when the server cannot be asked.
    func runningTurns(api: KeloApi) async -> [(id: String, source: String)]? {
        guard let j = try? await api.request("GET", "/api/agent/status") else { return nil }
        return (j["running"]?.arrayValue ?? []).map { (id: $0["turn_id"]?.text ?? "", source: $0["source"]?.text ?? "") }
    }

    /// The chat reply the server runs now: its id, nil when none runs. Throws when the server cannot be asked.
    func runningChatTurn(api: KeloApi) async throws -> String? {
        let j = try await api.request("GET", "/api/agent/status")
        let chat = (j["running"]?.arrayValue ?? []).first { ($0["source"]?.text ?? "") == "chat" && !($0["turn_id"]?.text ?? "").isEmpty }
        return chat?["turn_id"]?.text
    }

    /// Asks the server about a send whose answer was lost, by its client id (GET /api/messages/by-client-id/{id}). A server without the
    /// route (404, an older server) is asked by its recent messages instead. Sends nothing. `unknown` when the answer cannot be had: no
    /// network, a failure, a POST with this id still being handled, or a page that does not reach back to the send.
    func checkSend(api: KeloApi, _ lost: LostSend) async -> SendCheck {
        do {
            let j = try await api.request("GET", "/api/messages/by-client-id/\(lost.sendId)")
            if j["pending"]?.boolValue == true { return .unknown }
            if j["stored"]?.boolValue == true {
                if j["state"]?.text == "not_started" { return .notStarted }
                let running = j["state"]?.text == "running" ? j["turn_id"]?.text : nil
                return .stored(turnId: running.flatMap { $0.isEmpty ? nil : $0 })
            }
            do { return .notStored(turnId: try await runningChatTurn(api: api)) } catch { return .unknown }
        } catch let e as ApiError where e.status == 404 {
            return await checkByMessages(api: api, lost)
        } catch {
            return .unknown
        }
    }

    /// The older server's check: this user's text, stored after the send (by message id, never by the clock), in the newest page.
    private func checkByMessages(api: KeloApi, _ lost: LostSend) async -> SendCheck {
        let page: [ChatMessage]
        do { page = ChatMessage.parseList(try await api.request("GET", "/api/messages?limit=\(Self.page)")) } catch { return .unknown }
        if page.contains(where: { $0.role == "user" && $0.content == lost.text && $0.id > lost.afterId }) {
            return .stored(turnId: try? await runningChatTurn(api: api))
        }
        // not in the page: stored after all only if the page does not reach back to the send
        let reaches = page.count < Self.page || (page.first.map { $0.id <= lost.afterId } ?? true)
        guard reaches else { return .unknown }
        do { return .notStored(turnId: try await runningChatTurn(api: api)) } catch { return .unknown }
    }

    /// 다시 시도 of a send that did not arrive: the server is asked first, with the SAME id. A reply that runs is followed; a stored
    /// message shows with the newest page; a message the server does not have is sent once more with the same id; an unknown answer
    /// sends nothing and says the message may be there.
    func resend(_ text: String, lost: LostSend) {
        guard !busy, let api = api() else { return }
        Task { [weak self] in
            guard let self else { return }
            let check = await self.checkSend(api: api, lost)
            guard !self.busy else { return }
            switch check {
            case .notStarted:
                self.startRepeat(lost)   // stored with no turn: the owner's 다시 시도 repeats the send once, with the same id
            case .notStored(nil):
                // what the first send carried goes again (its files, answers, secret choice, auto text, call)
                self.start(text, fromComposer: false, tookAttachments: false, answers: lost.answers, secrets: lost.secrets,
                           files: lost.files, autoText: lost.autoText, call: lost.call, lost: lost)
            case .stored(let turn?):
                self.deliver(lost.sendId)   // stored, its reply runs: delivered (Kotlin: Followed -> pendingForget)
                self.followTurn(turn, lost: lost)
            case .notStored(let turn?):
                self.followTurn(turn, lost: lost)
            case .stored(nil):
                self.deliver(lost.sendId)
                try? await self.reloadNow()
            case .unknown:
                self.addError(.maybeSent(lost))
            }
        }
    }

    /// The POST of a send failed without an answer: the server is asked with the same id. A reply that runs is followed, a stored message
    /// shows, a message the server does not have is NotSent (다시 시도 sends it again), an unknown answer is MaybeSent. Returns whether the
    /// reply was followed to its end.
    func recoverLost(api: KeloApi, _ lost: LostSend, line: LineSink, repeating: Bool) async -> Bool {
        switch await checkSend(api: api, lost) {
        case .notStarted:
            // stored, no turn ever started: the app repeats the send once by itself (the server starts the answer for the stored
            // message); a repeat that fails too is an arrived row (the repeat itself never repeats again)
            if repeating { addError(.notStarted(lost)) } else { repeatNext = lost }
        case .stored(let turn?):
            deliver(lost.sendId)   // stored: delivered, its reply is followed
            let done = await followRunning(api: api, turnId: turn, line: line)
            if !Task.isCancelled { await noteLost(api: api, lost) }
            return done
        case .notStored(let turn?):   // a reply of another ask runs; this message is not stored: NotSent after it
            let done = await followRunning(api: api, turnId: turn, line: line)
            if !Task.isCancelled { await noteLost(api: api, lost) }
            return done
        case .stored(nil):
            deliver(lost.sendId)
            repliesCame = true
        case .notStored(nil): addError(.notSent(lost))
        case .unknown: addError(.maybeSent(lost))
        }
        return false
    }

    /// The send again with its own id, files, answers and choices, as a repeat (no second bubble: the first one is on screen).
    func startRepeat(_ lost: LostSend) {
        start(lost.text, fromComposer: false, tookAttachments: false, answers: lost.answers, secrets: lost.secrets, files: lost.files,
              autoText: lost.autoText, call: lost.call, lost: lost, repeating: true)
    }

    /// After a reply that followed a lost send ended: the send is checked once more. Stored: the newest page shows it. Otherwise NotSent
    /// (not stored) or MaybeSent (unknown).
    func noteLost(api: KeloApi, _ lost: LostSend) async {
        switch await checkSend(api: api, lost) {
        case .stored:
            deliver(lost.sendId)
            repliesCame = true
        case .notStored: setLostRow(lost.sendId, .notSent(lost))
        case .notStarted: setLostRow(lost.sendId, .notStarted(lost))
        case .unknown: setLostRow(lost.sendId, .maybeSent(lost))
        }
    }

    /// The red row of [sendId] becomes [e], or a new row is added when none is on screen (no second row for one send).
    private func setLostRow(_ sendId: String, _ e: ChatError) {
        if let i = items.firstIndex(where: { rowSendId($0) == sendId }) {
            items[i] = .error(key: items[i].key, e)
        } else {
            addError(e)
        }
    }

    /// On return: a send the phone was unsure of is checked again. Stored: its row goes and the newest page loads. Not stored and nothing
    /// running: the row says NotSent. Anything else stays as it is.
    func recheckMaybeSent() async {
        guard let api = api() else { return }
        let unsure = items.compactMap { item -> (rowKey: String, lost: LostSend)? in
            if case .error(let k, .maybeSent(let l)) = item { return (k, l) }
            return nil
        }
        for (rowKey, lost) in unsure {
            switch await checkSend(api: api, lost) {
            case .stored:
                setRow(rowKey, nil)
                forgetPending(lost.sendId)
                if !busy { try? await reloadNow() }
            case .notStored(nil):
                setRow(rowKey, .notSent(lost))
            case .notStarted:
                if !busy { startRepeat(lost) }   // its row goes with the repeat; it is not left as "maybe"
            default:
                break
            }
        }
    }

    /// Replaces the error row `rowKey` with `e`, or removes it (nil).
    private func setRow(_ rowKey: String, _ e: ChatError?) {
        guard let i = items.firstIndex(where: { $0.key == rowKey }) else { return }
        if let e { items[i] = .error(key: rowKey, e) } else { items.remove(at: i) }
    }

    /// The line of one reply: `trackLine` shows the reconnect line from [ReconnectRules]; the callbacks report it.
    func trackLine(_ line: LineSink) -> Task<Void, Never> {
        let wakes = wakeSignal
        let visible = visibleFlag
        return Task { @MainActor [weak self] in
            while !Task.isCancelled {
                guard let self else { return }
                let on = ReconnectRules.showLine(downSince: line.downSince, visible: visible.value, now: LineSink.nowMs())
                if self.reconnecting != on { self.reconnecting = on }
                // OPEN: not owner-decided (the 1 s watch tick); the value stays until the owner decides
                await wakes.sleep(millis: 1_000)
            }
        }
    }

    /// The follower of one reply: its line reports to the status line, a return cuts the waits short, and breaks count only on screen.
    func makeFollower(api: KeloApi, canCall: @escaping @Sendable () -> Bool, amend: Bool, line: LineSink) -> TurnFollower {
        let wakes = wakeSignal
        let visible = visibleFlag
        let reported = FollowLine(down: { line.down() },
                                  up: { line.up(); Task { @MainActor [weak self] in self?.reconnecting = false } })
        return TurnFollower(api: KeloTurnApi(api: api, canCall: canCall, amend: amend), line: reported, visible: { visible.value },
                            wake: { await wakes.next() }, sleep: { ms in await wakes.sleep(millis: ms) })
    }

    /// Follows a reply the server started for this phone after its POST failed (the message was stored). True when the reply is over.
    func followRunning(api: KeloApi, turnId id: String, line: LineSink) async -> Bool {
        let tf = makeFollower(api: api, canCall: canCall, amend: false, line: line)
        do {
            turnId = id
            _ = try await tf.follow(id: id) { ev in await MainActor.run { self.apply(ev) } }
            return true
        } catch is CancellationError {
            return false
        } catch let e as ApiError {
            if e.status != 404 { addError(e.isNetwork ? .network : .message(e.detail)) }
            return false
        } catch {
            addError(.message(String(describing: error)))
            return false
        }
    }
}
