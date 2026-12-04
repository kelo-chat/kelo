import Foundation
import KeloCore
import KeloShared

// Sending a message and following its reply (or a reply the server started by itself), the Stop button, and error rows.

extension ChatModel {
    func apply(_ ev: TurnEvent) {
        onTurnEvent?(ev)
        onCallTurnEvent?(turnCall, ev)
        if turnCall != nil && CallRules.isAnswer(ev) { callQuiet = false }
        if case .paymentStep(let step) = ev { paymentSteps = PaymentStepRules.upsert(paymentSteps, step) }
        if case .pinNeeded(let need) = ev {
            pinNeeds = PinNeedRow.upsert(pinNeeds, need)
            if pinOnAllow.remove(need.slotId) != nil { releasePin(need.slotId) }
        }
        if phase != nil { phase = ChatReducer.phase(phase, ev, now: clock()) }
        let next = ChatReducer.apply(items, ev, newKey: key, now: Int64(Date().timeIntervalSince1970 * 1000))
        items = turnCall.map { CallCards.tagNew(before: items, after: next, callId: $0) } ?? next
        switch ev {
        case .error, .stepLimit: onEvent(.error)
        case .paymentAuto: onEvent(.paymentAuto)
        case .followup: loadFollowups()
        case .nestChanged(let id): NestLive.post(id)   // an open Nest screen reloads at once
        case .humanCheck: refreshAsks(force: true)   // the hand-over card (or its folded line) at the bottom, at once
        default: break
        }
        if ChatReducer.isReplies(ev) { repliesCame = true }
        app.activity.follow(ev)
        #if canImport(ActivityKit) && os(iOS)
        if case .toolStarted(let t) = ev, !t.hidden, !liveStarted, !turnId.isEmpty, let api = api() {
            liveStarted = true
            ReplyLiveActivity.shared.stepStarted(turnId: turnId, label: t.label.isEmpty ? t.name : t.label, api: api) { [weak self] in self?.stop() }
        }
        #endif
    }

    /// The ready attachments' stored names.
    public var uploading: Bool { attachments.contains { $0.state == .uploading } }
    public var ready: [Attachment] { attachments.filter { $0.state == .done } }

    /// Whether 보내기 (or 중지) can be pressed.
    public var canSend: Bool {
        busy || (!uploading && (!input.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty || !ready.isEmpty))
    }

    private var perMessage: Int? {
        let limits = api()?.uploadLimits.knownNow()
        guard let limits else { return UploadLimits.oldServerPerMessage }
        return limits.perMessage
    }

    /// Sends `given` (a card's "에이전트에게 알리기", 다시 시도, a quick reply) or the typed text with the uploaded attachments.
    public func send(_ given: String? = nil, words: AttachmentWords? = nil, answers: [ReplyAnswer] = []) {
        if busy || secretAsk != nil || consentAsk != nil || (given == nil && uploading) { return }
        let took = given == nil && words != nil
        let sending = took ? TrayRules.toSend(ready.filter { $0.stored != nil }, perMessage: perMessage) : []
        let keep = Set(ready.filter { $0.stored != nil }.map(\.id)).subtracting(Set(sending.map(\.id)))
        let names = sending.compactMap(\.stored)
        let text: String
        if let given { text = given.trimmingCharacters(in: .whitespacesAndNewlines) }
        else if let words { text = AttachmentText.compose(input, names: names, words: words) }
        else { text = input.trimmingCharacters(in: .whitespacesAndNewlines) }
        guard !text.isEmpty else { return }
        // the files go with the message (the server keeps them with it, chat_attachments.py); nothing typed = the app's own sentence
        let files = sending.compactMap { a in
            a.stored.map { MessageFile(name: a.name, path: $0.hasPrefix("uploads/") ? $0 : "uploads/" + $0, kind: a.image ? "image" : "document") }
        }
        start(text, fromComposer: given == nil, tookAttachments: took, answers: answers, secrets: nil, files: files,
              autoText: !files.isEmpty && input.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty, keepInTray: keep)
    }

    /// The uploaded files waiting in the tray, as a message's files (a held-back message sent again takes them along).
    func trayFiles(_ took: Bool) -> [MessageFile] {
        guard took else { return [] }
        return TrayRules.toSend(ready.filter { $0.stored != nil }, perMessage: perMessage).compactMap { a in
            a.stored.map { MessageFile(name: a.name, path: $0.hasPrefix("uploads/") ? $0 : "uploads/" + $0, kind: a.image ? "image" : "document") }
        }
    }

    func trayKeep(_ took: Bool) -> Set<String> {
        guard took else { return [] }
        let r = ready.filter { $0.stored != nil }
        let sending = TrayRules.toSend(r, perMessage: perMessage)
        return Set(r.map(\.id)).subtracting(Set(sending.map(\.id)))
    }

    public func sendFromCall(text: String, callId: String, amend: Bool) -> Bool {
        if busy || secretAsk != nil || consentAsk != nil { return false }
        start(text, fromComposer: false, tookAttachments: false, answers: [], secrets: nil, files: [], autoText: false, call: callId, amend: amend)
        return true
    }

    /// The owner went on talking before this call turn answered: the turn stops and the owner's bubble of it goes (the call sends the
    /// words again with the rest, as an amend). False when it is not this call's turn, or anything of the answer came.
    public func takeBackFromCall(callId: String) -> Bool {
        guard busy, turnCall == callId, callQuiet, turn != nil else { return false }
        callQuiet = false
        if let i = items.lastIndex(where: { $0.asMsg != nil }), let m = items[i].asMsg, m.mine, m.callId == callId { items.remove(at: i) }
        stop()
        return true
    }

    public func followFromCall(turnId: String, callId: String) -> Bool {
        followTurn(turnId, call: callId)
    }

    /// Starts the reply to `text`. `secrets` = `SecretGuard.allow` only when the owner chose "Send as is" on the secret sheet. When
    /// the server holds the message back for a secret (409), its bubble goes again, the composer and the attachments come back as
    /// they were, and `secretAsk` opens the sheet (no error row, no failed reply).
    /// `lost`: a resend of a send whose answer was lost (the same client id and `afterId`); nil for a new send.
    func start(_ text: String, fromComposer: Bool, tookAttachments: Bool, answers: [ReplyAnswer], secrets: String?,
               files: [MessageFile] = [], autoText: Bool = false, call: String? = nil, amend: Bool = false, keepInTray: Set<String> = [],
               lost: LostSend? = nil, repeating: Bool = false) {
        // a search window on screen: the newest page comes back first, so the reply lands under the newest messages (not in a gap)
        if hasNewer {
            leaveWindow { [weak self] in
                self?.start(text, fromComposer: fromComposer, tookAttachments: tookAttachments, answers: answers, secrets: secrets,
                            files: files, autoText: autoText, call: call, amend: amend, keepInTray: keepInTray, lost: lost, repeating: repeating)
            }
            return
        }
        guard let api = api() else { return }
        // one id per send (the same again on a resend); the newest stored message when it is sent tells a later check which reply is new
        let sendId = lost?.sendId ?? newSendId()
        let afterId = lost?.afterId ?? (items.compactMap { $0.asMsg?.id }.max() ?? 0)
        let bubble = lost?.bubbleKey ?? key()   // the send's own bubble: a retry reuses the key its first start made (R6-2)
        let sent = LostSend(sendId: sendId, text: text, afterId: afterId, files: files, answers: answers, secrets: secrets,
                            autoText: autoText, call: call, bubbleKey: bubble)
        rememberPending(sent)   // kept until the reply is over or the server is known not to have it: a kill in between is checked on the next start
        if lost != nil { dropRows(sendId) }   // the resend replaces the row while it runs (its entry stays: it is still pending)
        let beforeInput = input
        let beforeAttachments = attachments
        if fromComposer {
            input = ""
            if tookAttachments { attachments = attachments.filter { keepInTray.contains($0.id) } }
            saving?.cancel()
            app.cache.put("draft", "")
        }
        busy = true
        turnCall = call
        callQuiet = call != nil
        phase = Phase(.waiting, since: clock())
        // a repeat of a send, or a retry whose bubble is still on screen, adds no bubble
        if !repeating && !items.contains(where: { $0.key == bubble }) {
            items.append(.msg(.init(key: bubble, mine: true, text: text, at: Int64(Date().timeIntervalSince1970 * 1000), files: files, autoText: autoText, fromCall: call != nil, callId: call)))
        }
        onEvent(.sent)
        app.activity.startFollowing()
        let canCallFn = canCall
        let line = LineSink()
        lineTask = trackLine(line)
        followedLine = line
        let tf = makeFollower(api: api, canCall: canCallFn, amend: amend && call != nil, line: line)
        turn = Task { [weak self] in
            var finished = false
            do {
                // a reply that ended while the phone was away is finished too: its stored answer is loaded at the end
                _ = try await tf.talk(
                    text: text, timezone: TimeZone.current.identifier, answers: answers,
                    secrets: secrets, attachments: files.map(\.path), autoText: autoText, call: call, clientMessageId: sendId, onId: { id in
                    await MainActor.run { self?.turnId = id; self?.app.cache.put("following", id) }
                }) { ev in
                    await MainActor.run { self?.apply(ev) }
                }
                self?.forgetPending(sendId)   // answered without a reply id (the server has it: "again", empty id)
                finished = true
            } catch is CancellationError {
                self?.forgetPending(sendId)   // the owner stopped the send: it is not checked again (Kotlin: a cancelled send is forgotten)
            } catch let e as ApiError {
                if e.code == "message_too_long", let self {
                    // the server's window check: nothing was stored or sent; the text goes back, the sentence says why (never cut)
                    self.fresh.remove(bubble)
                    self.items.removeAll { $0.key == bubble }
                    if fromComposer { self.input = beforeInput }
                    if tookAttachments {
                        let currentIds = Set(self.attachments.map(\.id))
                        self.attachments = beforeAttachments.filter { !currentIds.contains($0.id) } + self.attachments
                    }
                    self.addError(.message(e.detail))
                } else if secrets == nil, let held = SecretGuard.of(e), let self {
                    // nothing was sent to the model or stored: no bubble left behind, the text back where it was
                    self.forgetPending(sendId)
                    self.fresh.remove(bubble)
                    self.items.removeAll { $0.key == bubble }
                    if fromComposer { self.input = beforeInput }
                    if tookAttachments {
                        let currentIds = Set(self.attachments.map(\.id))
                        self.attachments = beforeAttachments.filter { !currentIds.contains($0.id) } + self.attachments
                    }
                    self.onCallQuestion?(self.turnCall)
                    self.secretAsk = SecretAsk(found: held, text: text, answers: answers, fromComposer: fromComposer,
                                               tookAttachments: tookAttachments, composer: fromComposer ? beforeInput : "",
                                               composerSpans: fromComposer ? SecretGuard.composerSpans(beforeInput, held.spans) : [])
                } else if let need = AiConsent.of(e), let self {
                    // nobody agreed yet: nothing was stored or sent; the text goes back and the question opens
                    self.forgetPending(sendId)
                    self.fresh.remove(bubble)
                    self.items.removeAll { $0.key == bubble }
                    if fromComposer { self.input = beforeInput }
                    if tookAttachments {
                        let currentIds = Set(self.attachments.map(\.id))
                        self.attachments = beforeAttachments.filter { !currentIds.contains($0.id) } + self.attachments
                    }
                    self.onCallQuestion?(self.turnCall)
                    self.consentError = nil
                    self.consentAsk = ConsentAsk(need: need, text: text, answers: answers, fromComposer: fromComposer,
                                                 tookAttachments: tookAttachments, secrets: secrets)
                } else if let self, self.turnId.isEmpty, ChatModel.mayHaveArrived(e) {
                    // the POST failed in a way that may have reached the server (no answer, a gateway error, a 500 after the store, a timeout,
                    // a rate limit): the server is asked with the same id; a message it does not have is shown as not sent (다시 시도 sends it
                    // again with that id), a stored one is followed or shown, never sent by itself. A definite refusal (a 4xx with its own
                    // words, a model that is not chosen) says its words: nothing was stored, so there is nothing to look up.
                    finished = await self.recoverLost(api: api, sent, line: line, repeating: repeating)
                } else {
                    let err: ChatError = e.isNetwork ? .network : (ChatRules.modelRequired(e) ? .pickModel(e.detail) : .message(e.detail))
                    if let self, self.turnId.isEmpty {
                        // a definite refusal: the server kept nothing, so the pending entry goes (Kotlin: pendingForget); the row keeps the
                        // send for a tapped 다시 시도, which sends it again with the same client id
                        self.forgetPending(sendId)
                        self.addRefused(err, sent)
                    } else {
                        self?.addError(err)
                    }
                }
            } catch {
                if let self, self.turnId.isEmpty {
                    finished = await self.recoverLost(api: api, sent, line: line, repeating: repeating)
                } else {
                    self?.addError(.message(String(describing: error)))
                }
            }
            self?.endTurn(finished: finished)
            if let again = self?.repeatNext {   // a stored send with no turn: repeated once, after this attempt has ended
                self?.repeatNext = nil
                self?.startRepeat(again)
            }
        }
    }

    private func endTurn(finished: Bool) {
        turn = nil
        turnCall = nil
        followedLine = nil
        callQuiet = false
        #if canImport(ActivityKit) && os(iOS)
        if liveStarted { ReplyLiveActivity.shared.finished(state: finished ? "done" : (Task.isCancelled ? "stopped" : "failed")) }
        #endif
        turnId = ""
        liveStarted = false
        lineTask?.cancel()
        lineTask = nil
        reconnecting = false
        app.cache.put("following", "")   // the reply is over: nothing to pick up again after a kill
        app.activity.stopFollowing(finished: finished)
        // questions nobody answered are denied by the server once the reply is over
        busy = false
        phase = nil
        if !pendingRetries.isEmpty {   // the first 다시 시도 tapped during the reply runs now; the rest follow when it ends
            run(pendingRetries.removeFirst())
        }
        if let hit = pendingHit {   // a search hit that waited for the reply opens now (OpenAt.Later)
            pendingHit = nil
            Task { [weak self] in await self?.openSearchHit(hit) }
        }
        items = ChatReducer.endTurn(items)
        secrets = SecretRules.settled(secrets)   // answered entries go with the reply's end; open ones stay (spec 5.16)
        if finished { onEvent(.replyDone) }
        // the answer buttons and cards ride on the stored message, and the stored text is the tidier one: after every finished reply the
        // newest page is loaded again and swaps in place (the streamed rows keep their keys, ChatReducer.mergeStored)
        if repliesCame || finished {
            repliesCame = false
            Task { [weak self] in try? await self?.reloadNow(afterReply: finished) }
        } else {
            remember()
        }
        loadFollowups()
        refreshSecrets()
    }

    /// Follows a reply the server started by itself for this phone (a secure entry saved after the reply that asked had ended): the
    /// same status line, events and end as a reply sent from here, without a bubble of the user's own.
    @discardableResult
    public func followTurn(_ turnId: String, call: String? = nil, lost: LostSend? = nil) -> Bool {
        guard !busy, let api = api() else { return false }
        busy = true
        turnCall = call
        callQuiet = false
        self.turnId = turnId
        phase = Phase(.waiting, since: clock())
        app.activity.startFollowing()
        let canCallFn = canCall
        let line = LineSink()
        lineTask = trackLine(line)
        followedLine = line
        app.cache.put("following", turnId)
        let tf = makeFollower(api: api, canCall: canCallFn, amend: false, line: line)
        turn = Task { [weak self] in
            var finished = false
            do {
                _ = try await tf.follow(id: turnId) { ev in
                    await MainActor.run { self?.apply(ev) }
                }
                finished = true
            } catch is CancellationError {
            } catch let e as ApiError {
                if e.status != 404 { self?.addError(e.isNetwork ? .network : .message(e.detail)) }
            } catch {
                self?.addError(.message(String(describing: error)))
            }
            // a reply followed for a lost send: the send is checked once more (still not stored: NotSent, 다시 시도 sends it again)
            if finished, let lost, let self, let api = self.api() { await self.noteLost(api: api, lost) }
            self?.endTurn(finished: finished)
        }
        return true
    }

    /// 다시 시도: a send that did not arrive (`notSent`) is asked about first and sent again with the SAME id (`resend`); anything else is
    /// a new ask with a new id.
    public func retry(_ key: String) {
        guard let action = retryAction(key) else { return }
        if busy {   // waits for the reply (and its check), then runs; taps are kept in order, one at a time (Kotlin)
            if !pendingRetries.contains(action) { pendingRetries.append(action) }   // the same tap twice runs once
            return
        }
        run(action)
    }

    /// What 다시 시도 on [key] sends, decided now: a not-sent or refused send goes again with its own client id; anything else is a new ask.
    func retryAction(_ key: String) -> RetryAction? {
        guard let text = MessageActions.retryText(items, key: key) else { return nil }
        if let item = items.first(where: { $0.key == key }), case .error(_, .notSent(let lost)) = item { return .resend(text, lost) }
        if let item = items.first(where: { $0.key == key }), case .error(_, .notStarted(let lost)) = item { return .resend(text, lost) }
        if let sent = refusedSends[key] { return .resend(text, sent) }   // the server checks the id, then sends it again
        return .ask(text)
    }

    func run(_ action: RetryAction) {
        switch action {
        case .resend(let text, let lost): resend(text, lost: lost)
        case .ask(let text): send(text)
        }
    }

    /// The Stop button: cancelling the reply tells the server to stop (DELETE /api/turns/{id}).
    public func stop() { turn?.cancel() }

    public func showError(_ e: ChatError) { addError(e) }

    func addError(_ e: ChatError) {
        items.append(.error(key: key(), e))
        onEvent(.error)
    }

    /// A refusal of a send (its row keeps the send, so 다시 시도 reuses the client id).
    func addRefused(_ e: ChatError, _ sent: LostSend) {
        let k = key()
        refusedSends[k] = sent
        items.append(.error(key: k, e))
        onEvent(.error)
    }
}
