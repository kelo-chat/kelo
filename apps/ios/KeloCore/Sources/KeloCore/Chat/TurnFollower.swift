import Foundation

/// The three calls a reply needs; `KeloTurnApi` is the real one, tests use a fake.
public protocol TurnApi: Sendable {
    /// POST /api/turns {text, timezone} -> id
    func start(text: String, timezone: String) async throws -> String
    /// The same with "answers": the quick-reply fields `text` answers (their plain forms; the server checks them).
    func start(text: String, timezone: String, answers: [ReplyAnswer]) async throws -> String
    /// The same with "secrets": "allow" (the owner chose to send a message the server held back for a secret; `SecretGuard`).
    func start(text: String, timezone: String, answers: [ReplyAnswer], secrets: String?) async throws -> String
    /// The same with the files sent with it ("attachments": "uploads/<name>" paths, kept with the message by the server) and
    /// "auto_text": the text is the app's own sentence (nothing was typed), so the bubbles show only the files.
    func start(text: String, timezone: String, answers: [ReplyAnswer], secrets: String?, attachments: [String], autoText: Bool) async throws -> String
    /// The same with "call": the call id when the message comes from a voice call in the Kelo app.
    func start(text: String, timezone: String, answers: [ReplyAnswer], secrets: String?, attachments: [String], autoText: Bool, call: String?) async throws -> String
    /// The same with "client_message_id": the app's own id for this send (one per send; a resend keeps it). The server answers with the
    /// turn it has for that id ("again"), or an empty id when that reply is already over.
    func start(text: String, timezone: String, answers: [ReplyAnswer], secrets: String?, attachments: [String], autoText: Bool, call: String?, clientMessageId: String?) async throws -> String
    /// GET /api/turns/{id}?after=n&wait=20
    func poll(id: String, after: Int) async throws -> TurnPoll
    /// DELETE /api/turns/{id}
    func stop(id: String) async throws
    /// Follows reply `id` over its WebSocket from event `after`: `onEvent` gets (seq, event) in order (it may throw to end the socket;
    /// that error comes out). `onAlive` is called for every message the socket gets, pings included (a sign of life). Answers how it
    /// ended. The default (fakes, older code) says the socket is not available, so the follower polls.
    func socket(id: String, after: Int, onAlive: @escaping @Sendable () -> Void, onEvent: @Sendable (Int, TurnEvent) async throws -> Void) async throws -> SocketEnd
}

/// How a reply's WebSocket ended.
public enum SocketEnd: Equatable, Sendable {
    /// The reply is over; `next` = the count of its events.
    case done(next: Int)
    /// The server does not know the reply (GET would answer 404).
    case gone
    /// Closed or failed before the reply was over (no signal, a proxy cut it, 4401 ...).
    case broken
    /// No socket here (a fake, or the route refused the upgrade at once).
    case unavailable
}

/// Whether sockets are tried at all: one per app process. After a route did not let them through they are skipped for `blockMs`.
public enum SocketGate {
    public static let blockMs: Int64 = 10 * 60_000
    private static let until = Box(0)
    public static func isOpen(_ now: Int64) -> Bool { now >= until.value }
    public static func block(_ now: Int64) { until.value = now + blockMs }
    static func reset() { until.value = 0 }

    private final class Box: @unchecked Sendable {
        private let lock = NSLock()
        private var v: Int64
        init(_ v: Int64) { self.v = v }
        var value: Int64 { get { lock.withLock { v } } set { lock.withLock { v = newValue } } }
    }
}

public extension TurnApi {
    func socket(id: String, after: Int, onAlive: @escaping @Sendable () -> Void, onEvent: @Sendable (Int, TurnEvent) async throws -> Void) async throws -> SocketEnd { .unavailable }
    func start(text: String, timezone: String, answers: [ReplyAnswer]) async throws -> String { try await start(text: text, timezone: timezone) }
    func start(text: String, timezone: String, answers: [ReplyAnswer], secrets: String?) async throws -> String {
        guard secrets == nil else { throw ApiError(status: ApiError.noResponse, detail: "secrets") }
        return try await start(text: text, timezone: timezone, answers: answers)
    }
    func start(text: String, timezone: String, answers: [ReplyAnswer], secrets: String?, attachments: [String], autoText: Bool) async throws -> String {
        try await start(text: text, timezone: timezone, answers: answers, secrets: secrets, attachments: attachments, autoText: autoText, call: nil)
    }
    func start(text: String, timezone: String, answers: [ReplyAnswer], secrets: String?, attachments: [String], autoText: Bool, call: String?) async throws -> String {
        try await start(text: text, timezone: timezone, answers: answers, secrets: secrets, attachments: attachments, autoText: autoText)
    }
    /// A fake or an older app path: the id is dropped and the send goes the way it always did.
    func start(text: String, timezone: String, answers: [ReplyAnswer], secrets: String?, attachments: [String], autoText: Bool, call: String?, clientMessageId: String?) async throws -> String {
        if call != nil { return try await start(text: text, timezone: timezone, answers: answers, secrets: secrets, attachments: attachments, autoText: autoText, call: call) }
        if !attachments.isEmpty { return try await start(text: text, timezone: timezone, answers: answers, secrets: secrets, attachments: attachments, autoText: autoText) }
        if secrets != nil { return try await start(text: text, timezone: timezone, answers: answers, secrets: secrets) }
        if answers.isEmpty { return try await start(text: text, timezone: timezone) }
        return try await start(text: text, timezone: timezone, answers: answers)
    }
}

/// Builds the POST /api/turns body (KeloTurnApi and tests).
public enum TurnBody {
    public static func of(text: String, timezone: String, answers: [ReplyAnswer] = [], secrets: String? = nil, attachments: [String] = [],
                          autoText: Bool = false, call: String? = nil, canCall: Bool = false, amend: Bool = false, clientMessageId: String? = nil) -> JSON {
        // "ai_consent": held back (428) until someone agreed on this server (AiConsent)
        var body: [String: JSON] = ["text": .string(text), "timezone": .string(timezone), "ai_consent": .string(AiConsent.check)]
        if let secrets { body["secrets"] = .string(secrets) }
        if !attachments.isEmpty {
            body["attachments"] = .array(attachments.map { .object(["path": .string($0)]) })
            if autoText { body["auto_text"] = .bool(true) }
        }
        if !answers.isEmpty {
            body["answers"] = .array(answers.map { .object(["question": .number(Double($0.question)), "value": .string($0.value)]) })
        }
        if let call { body["call"] = .string(call) }
        if amend, call != nil { body["amend"] = .bool(true) }   // replaces the call's unanswered words (server calls.py)
        if let clientMessageId { body["client_message_id"] = .string(clientMessageId) }   // the app's id for this send (a resend keeps it)
        body["can_call"] = .bool(canCall)
        return .object(body)
    }
}

/// One answered quick-reply question sent with the chat message (POST /api/turns "answers"): its place and the answer's plain form.
public struct ReplyAnswer: Equatable, Sendable, Codable {
    public var question: Int
    public var value: String
    public init(_ question: Int, _ value: String) { self.question = question; self.value = value }
}

public struct KeloTurnApi: TurnApi {
    public let api: KeloApi
    public let canCall: @Sendable () -> Bool
    /// The call's words replace its unanswered words (POST /api/turns "amend", with `call`).
    public let amend: Bool

    public init(api: KeloApi, canCall: @escaping @Sendable () -> Bool = { false }, amend: Bool = false) {
        self.api = api
        self.canCall = canCall
        self.amend = amend
    }

    public func start(text: String, timezone: String) async throws -> String {
        try await start(text: text, timezone: timezone, answers: [])
    }

    public func start(text: String, timezone: String, answers: [ReplyAnswer]) async throws -> String {
        try await start(text: text, timezone: timezone, answers: answers, secrets: nil)
    }

    public func start(text: String, timezone: String, answers: [ReplyAnswer], secrets: String?) async throws -> String {
        try await start(text: text, timezone: timezone, answers: answers, secrets: secrets, attachments: [], autoText: false)
    }

    public func start(text: String, timezone: String, answers: [ReplyAnswer], secrets: String?, attachments: [String], autoText: Bool) async throws -> String {
        try await start(text: text, timezone: timezone, answers: answers, secrets: secrets, attachments: attachments, autoText: autoText, call: nil)
    }

    public func start(text: String, timezone: String, answers: [ReplyAnswer], secrets: String?, attachments: [String], autoText: Bool, call: String?) async throws -> String {
        try await start(text: text, timezone: timezone, answers: answers, secrets: secrets, attachments: attachments, autoText: autoText, call: call, clientMessageId: nil)
    }

    public func start(text: String, timezone: String, answers: [ReplyAnswer], secrets: String?, attachments: [String], autoText: Bool, call: String?, clientMessageId: String?) async throws -> String {
        let body = TurnBody.of(text: text, timezone: timezone, answers: answers, secrets: secrets, attachments: attachments, autoText: autoText, call: call, canCall: canCall(), amend: amend, clientMessageId: clientMessageId)
        return try await api.request("POST", "/api/turns", body: body)["id"]?.text ?? ""
    }

    public func poll(id: String, after: Int) async throws -> TurnPoll {
        TurnPoll.parse(try await api.request("GET", "/api/turns/\(KeloApi.segment(id))?after=\(after)&wait=20"))
    }

    public func stop(id: String) async throws {
        try await api.request("DELETE", "/api/turns/\(KeloApi.segment(id))")
    }

    public func socket(id: String, after: Int, onAlive: @escaping @Sendable () -> Void, onEvent: @Sendable (Int, TurnEvent) async throws -> Void) async throws -> SocketEnd {
        try await TurnSocket(api: api).run(id: id, after: after, onAlive: onAlive, onEvent: onEvent)
    }
}

/// How a follow ended: the reply is over ([done]), or it ended while the phone was away and its result is stored ([endedAway]).
public enum FollowEnd: Equatable, Sendable {
    case done
    case endedAway
}

/// Where the follower reports that the line to the server is down, and back: once per change, not per attempt.
public struct FollowLine: Sendable {
    public var down: @Sendable () -> Void
    public var up: @Sendable () -> Void
    public init(down: @escaping @Sendable () -> Void = {}, up: @escaping @Sendable () -> Void = {}) { self.down = down; self.up = up }
    public static let none = FollowLine()
}

/// When the reconnect line shows (owner decision 2026-11-29, item 34): the line has been down for `noticeAfterMs` with the app on screen.
/// It is a status line while the answer keeps being made on the server, never a row of the chat (Android: ReconnectRules).
public enum ReconnectRules {
    public static let noticeAfterMs: Int64 = 15_000
    public static func showLine(downSince: Int64?, visible: Bool, now: Int64) -> Bool {
        guard let downSince else { return false }
        return visible && now - downSince >= noticeAfterMs
    }
}

/// The server pings a reply's socket every 25 s (server api/turns.py); a socket silent for `ms` is broken (more than two pings).
public enum KeloTurnSilence {
    // OPEN: not owner-decided (the 60 s silence limit and the backoff cap that uses it); the value stays until the owner decides
    public static let ms: UInt64 = 60_000
}

/// The watchdog's rule, apart from the timer (`TurnSocket.receive` waits `KeloTurnSilence.ms` for the next message; Android: SocketWatch).
public enum SocketWatch {
    /// `lastAt` and `now` in ms: silent for longer than [KeloTurnSilence.ms].
    public static func isSilent(lastAt: Int64, now: Int64) -> Bool { now - lastAt > Int64(KeloTurnSilence.ms) }
}

/// A return to the app: cuts the follower's waits short. Each waiter gets the next wake only (nothing is kept for a later one).
public final class WakeSignal: @unchecked Sendable {
    private let lock = NSLock()
    private var waiters: [UUID: CheckedContinuation<Void, Never>] = [:]
    public init() {}

    public func wake() {
        let all = lock.withLock { () -> [CheckedContinuation<Void, Never>] in
            let a = Array(waiters.values)
            waiters.removeAll()
            return a
        }
        all.forEach { $0.resume() }
    }

    public func next() async {
        let id = UUID()
        await withTaskCancellationHandler {
            await withCheckedContinuation { (c: CheckedContinuation<Void, Never>) in
                let cancelled = lock.withLock { () -> Bool in
                    if Task.isCancelled { return true }
                    waiters[id] = c
                    return false
                }
                if cancelled { c.resume() }
            }
        } onCancel: {
            let c = lock.withLock { waiters.removeValue(forKey: id) }
            c?.resume()
        }
    }

    /// A sleep that a wake ends early (the follower's backoff).
    public func sleep(millis: UInt64) async {
        await withTaskGroup(of: Void.self) { group in
            group.addTask { _ = try? await Task.sleep(nanoseconds: millis * 1_000_000) }
            group.addTask { await self.next() }
            await group.next()
            group.cancelAll()
        }
    }
}

/// Start a reply, then follow it with short requests instead of one long stream (Android chat/TurnFollower.kt). This is the app's
/// main path: quick tunnels and sleeping phones drop streams, and a dropped request is simply made again from the same place, so
/// nothing is lost while the reply keeps running on the server. Nothing gives up on a passing failure: the reply is followed for as
/// long as it runs. Returns how the reply ended.
///
/// [visible]: the app is on screen. Breaks while it is not do not count toward giving up on sockets (the poll fallback is for networks
/// where sockets do not get through, not for a phone that put the app away). [wake]: the app came back; a socket silent for longer
/// than `staleOnWakeMs` is reopened at once, without counting a try.
///
/// Cancelling the calling Task is the Stop button (or leaving the screen): the server is told to stop with DELETE /api/turns/{id}.
public struct TurnFollower: Sendable {
    /// Failed socket attempts in a row (without a new event) before the follower polls instead.
    public static let socketTries = 3
    /// A socket with no sign of life for this long is reopened when the app comes back (more than one server ping interval).
    // OPEN: not owner-decided (30 s comes from the brief, not from the owner); the value stays until the owner decides
    public static let staleOnWakeMs: Int64 = 30_000
    static let stopTimeoutNanos: UInt64 = 10_000_000_000

    let api: TurnApi
    let sleep: @Sendable (UInt64) async throws -> Void
    let clock: @Sendable () -> Int64
    let line: FollowLine
    let visible: @Sendable () -> Bool
    let wake: (@Sendable () async -> Void)?

    public init(api: TurnApi, clock: @escaping @Sendable () -> Int64 = { Int64(Date().timeIntervalSince1970 * 1000) },
                line: FollowLine = .none, visible: @escaping @Sendable () -> Bool = { true },
                wake: (@Sendable () async -> Void)? = nil,
                sleep: @escaping @Sendable (_ millis: UInt64) async throws -> Void = { try await Task.sleep(nanoseconds: $0 * 1_000_000) }) {
        self.api = api
        self.clock = clock
        self.line = line
        self.visible = visible
        self.wake = wake
        self.sleep = sleep
    }

    private struct SocketGap: Error {}
    private final class Position: @unchecked Sendable {
        private let lock = NSLock()
        private var v = 0
        var after: Int { lock.withLock { v } }
        func advance() { lock.withLock { v += 1 } }
        func set(_ n: Int) { lock.withLock { v = n } }
    }

    /// The line state of one follow: down at the first failed attempt of a series, up at the first sign of life after it.
    private final class LineState: @unchecked Sendable {
        private let lock = NSLock()
        private var isDown = false
        private var lastAliveAt: Int64
        private var reopen = false
        private let line: FollowLine
        private let clock: @Sendable () -> Int64

        init(line: FollowLine, clock: @escaping @Sendable () -> Int64) {
            self.line = line
            self.clock = clock
            lastAliveAt = clock()
        }

        var lastAlive: Int64 { lock.withLock { lastAliveAt } }

        func down() {
            let fire = lock.withLock { () -> Bool in
                if isDown { return false }
                isDown = true
                return true
            }
            if fire { line.down() }
        }

        func up() {
            let fire = lock.withLock { () -> Bool in
                if !isDown { return false }
                isDown = false
                return true
            }
            if fire { line.up() }
        }

        func alive() {
            let now = clock()
            lock.withLock { lastAliveAt = now }
            up()
        }

        /// A stale line was cut at a return: the flag is set and the silence clock restarts (the new line gets its own time).
        func markReopen() {
            let now = clock()
            lock.withLock {
                reopen = true
                lastAliveAt = now
            }
        }

        /// True once after a stale socket was cut at a wake.
        func takeReopen() -> Bool { lock.withLock { let r = reopen; reopen = false; return r } }
        /// Whether a stale socket was cut at a wake (the flag stays for [takeReopen]).
        func isReopening() -> Bool { lock.withLock { reopen } }
    }

    /// Anything that is not an answer from the server (a broken line, an unreadable body) counts as passing.
    public static func isTransient(_ e: Error) -> Bool {
        guard let a = e as? ApiError else { return true }
        return a.isTransient
    }

    /// The wait after the n-th failed try in a row (n >= 1): 0.5, 1, 2, 4, 8, 16, 32 s, then the silence limit (60 s) for every later try.
    public static func backoff(_ failures: Int) -> UInt64 {
        let shift = UInt64(min(max(failures, 1) - 1, 7))
        return min(UInt64(500) << shift, KeloTurnSilence.ms)
    }

    /// `secrets`: `SecretGuard.allow` only after the owner chose "Send as is" for a message the server held back.
    /// `clientMessageId`: the app's id for this send. An empty answer means the server has this message and its reply is over: nothing
    /// is followed (`.endedAway`).
    public func talk(text: String, timezone: String, answers: [ReplyAnswer] = [], secrets: String? = nil, attachments: [String] = [],
                     autoText: Bool = false, call: String? = nil, clientMessageId: String? = nil, onId: @Sendable (String) async -> Void = { _ in },
                     onEvent: @escaping @Sendable (TurnEvent) async -> Void) async throws -> FollowEnd {
        let id = try await api.start(text: text, timezone: timezone, answers: answers, secrets: secrets, attachments: attachments,
                                     autoText: autoText, call: call, clientMessageId: clientMessageId)
        guard !id.isEmpty else { return .endedAway }
        await onId(id)
        return try await follow(id: id, onEvent: onEvent)
    }

    /// Follows the reply `id` until it is over: one started here, or one the server started for this phone (a secure entry saved
    /// after the reply that asked had ended). Cancelling tells the server to stop, as for a reply sent from here.
    public func follow(id: String, onEvent: @escaping @Sendable (TurnEvent) async -> Void) async throws -> FollowEnd {
        let state = LineState(line: line, clock: clock)
        let position = Position()
        var broke = false   // had a break: the phone was away or the line dropped, so a 404 now means the reply ended meanwhile
        do {
            if SocketGate.isOpen(clock()) {
                var tries = 0          // breaks in a row without progress, counted only while the app is on screen
                var breaksInRow = 0    // for the backoff: every break without progress, on screen or not
                socket: while tries < TurnFollower.socketTries {
                    try Task.checkCancellation()
                    let before = position.after
                    let end = try await socketAttempt(id: id, after: before, state: state, position: position, onEvent: onEvent)
                    if state.takeReopen() { continue }   // a stale socket reopened at the app's return: not a try, no backoff
                    switch end {
                    case .done:
                        state.up()
                        return .done
                    case .gone:
                        if broke || position.after > 0 { return .endedAway }
                        throw ApiError(status: 404, detail: "that reply is gone (it was stopped, or finished a while ago)")
                    case .unavailable:
                        break socket
                    case .broken:
                        broke = true
                        state.down()
                        breaksInRow = position.after > before ? 1 : breaksInRow + 1
                        if visible() { tries = position.after > before ? 1 : tries + 1 }   // progress resets the count
                        try await pause(breaksInRow)
                    }
                }
                if tries >= TurnFollower.socketTries { SocketGate.block(clock()) }   // sockets do not get through here: poll for a while
            }
            return try await pollFrom(id: id, broke: broke, state: state, position: position, onEvent: onEvent)
        } catch is CancellationError {
            // tell the server, without letting the cancelled task cut the request short; give up after 10 s
            let api = self.api
            let stop = Task.detached { try? await api.stop(id: id) }
            let timer = Task.detached { try? await Task.sleep(nanoseconds: TurnFollower.stopTimeoutNanos); stop.cancel() }
            _ = await stop.value
            timer.cancel()
            throw CancellationError()
        }
    }

    /// The wait after a failed try. On screen: the backoff. Away: nothing is tried again until the app comes back (the wake).
    private func pause(_ failures: Int) async throws {
        if !visible(), let wake { await wake(); return }
        try await sleep(TurnFollower.backoff(failures))
    }

    /// One socket attempt. A socket silent for `staleOnWakeMs` when the app wakes is cut and reported as a reopen (`takeReopen`), not a break.
    private func socketAttempt(id: String, after: Int, state: LineState, position: Position,
                               onEvent: @escaping @Sendable (TurnEvent) async -> Void) async throws -> SocketEnd {
        let api = self.api
        let clock = self.clock
        let sock = Task { () -> SocketEnd in
            do {
                return try await api.socket(id: id, after: after, onAlive: { state.alive() }) { seq, ev in
                    state.alive()
                    let now = position.after
                    if seq == now { await onEvent(ev); position.advance() } else if seq > now { throw SocketGap() }
                }
            } catch {
                if error is CancellationError || Task.isCancelled { throw CancellationError() }
                return .broken
            }
        }
        let watch = Task {
            guard let wake = self.wake else { return }
            while !Task.isCancelled {
                await wake()
                if clock() - state.lastAlive > TurnFollower.staleOnWakeMs {
                    state.markReopen()
                    sock.cancel()
                    return
                }
            }
        }
        defer { watch.cancel() }
        return try await withTaskCancellationHandler { () async throws -> SocketEnd in
            do {
                return try await sock.value
            } catch is CancellationError {
                if state.isReopening() { return .broken }
                throw CancellationError()
            }
        } onCancel: {
            sock.cancel()
        }
    }

    /// One long-poll, raced with the app's return: a poll still waiting on a line that went stale while the app was away is cut and
    /// made again at once (nil), without counting as a failed try.
    private func pollRaced(id: String, after: Int, state: LineState) async throws -> TurnPoll? {
        let api = self.api
        let clock = self.clock
        let poll = Task { () -> TurnPoll in try await api.poll(id: id, after: after) }
        let watch = Task {
            guard let wake = self.wake else { return }
            while !Task.isCancelled {
                await wake()
                if clock() - state.lastAlive > TurnFollower.staleOnWakeMs {
                    state.markReopen()
                    poll.cancel()
                    return
                }
            }
        }
        defer { watch.cancel() }
        return try await withTaskCancellationHandler { () async throws -> TurnPoll? in
            do {
                let r = try await poll.value
                _ = state.takeReopen()   // a return that came too late to cut it: the answer is used
                return r
            } catch {
                if state.takeReopen() { return nil }
                throw error
            }
        } onCancel: {
            poll.cancel()
        }
    }

    /// The long-poll loop (GET /api/turns/{id}?after=n&wait=20), from event `after`. A passing failure waits and is made again, for as
    /// long as the reply is followed; a permanent one throws, except a 404 after a break or after events (the reply ended while away).
    private func pollFrom(id: String, broke broke0: Bool, state: LineState, position: Position,
                          onEvent: @escaping @Sendable (TurnEvent) async -> Void) async throws -> FollowEnd {
        var broke = broke0
        var failures = 0
        while true {
            try Task.checkCancellation()
            let r: TurnPoll
            do {
                guard let answer = try await pollRaced(id: id, after: position.after, state: state) else { continue }   // cut by a return
                r = answer
            } catch {
                if error is CancellationError || Task.isCancelled { throw CancellationError() }
                if let e = error as? ApiError, !e.isTransient {
                    if e.status == 404 && (broke || position.after > 0) { return .endedAway }
                    throw e
                }
                broke = true
                state.down()
                failures += 1
                try await pause(failures)
                continue
            }
            failures = 0
            state.alive()
            for e in r.events { await onEvent(e) }
            position.set(r.next)
            if r.done { return .done }
        }
    }
}

/// A reply's WebSocket (`GET /api/turns/{id}/ws?after=N`, bearer header; through a pinned KE2E key `/e2e/ws` with the sealed first
/// message, then every message sealed: `KE2ESocketHandshake`, the same as the live view).
struct TurnSocket {
    let api: KeloApi
    var session: URLSession = .shared
    private struct FromCallback: Error { let inner: Error }

    /// The socket's open (the upgrade answered 101): a sign of life before any message, since the server's first ping can come up to
    /// 25 s later. URLSession reports it to the session's delegate only.
    private final class OpenWatch: NSObject, URLSessionWebSocketDelegate, @unchecked Sendable {
        let onOpen: @Sendable () -> Void
        init(onOpen: @escaping @Sendable () -> Void) { self.onOpen = onOpen }
        func urlSession(_ session: URLSession, webSocketTask: URLSessionWebSocketTask, didOpenWithProtocol protocol: String?) { onOpen() }
    }

    private struct Silent: Error {}

    /// The next message, or [Silent] when none comes for `KeloTurnSilence.ms` (a half-open line after a return).
    private func receive(_ ws: URLSessionWebSocketTask) async throws -> URLSessionWebSocketTask.Message {
        try await withThrowingTaskGroup(of: URLSessionWebSocketTask.Message.self) { group in
            group.addTask { try await ws.receive() }
            group.addTask {
                try await Task.sleep(nanoseconds: KeloTurnSilence.ms * 1_000_000)
                throw Silent()
            }
            defer { group.cancelAll() }
            guard let m = try await group.next() else { throw Silent() }
            return m
        }
    }

    func run(id: String, after: Int, onAlive: @escaping @Sendable () -> Void, onEvent: @Sendable (Int, TurnEvent) async throws -> Void) async throws -> SocketEnd {
        let path = "/api/turns/\(KeloApi.segment(id))/ws?after=\(after)"
        let pin = api.e2e?.state.pin
        guard var inner = try? api.makeRequest(path), let target = inner.url.flatMap({ TurnSocket.socketURL($0) }) else { return .unavailable }
        var req = inner   // the bearer header stays on a plain socket
        if pin == nil { req.url = target }
        else if let e2e = LiveSocket.e2eURL(baseUrl: api.baseUrl) { req = URLRequest(url: e2e) }
        else { return .unavailable }
        inner.httpMethod = "GET"
        // a session of its own for this socket: its delegate hears the open (the shared session has no delegate)
        let openSession = URLSession(configuration: session.configuration, delegate: OpenWatch(onOpen: onAlive), delegateQueue: nil)
        let ws = openSession.webSocketTask(with: req)
        ws.resume()
        defer {
            ws.cancel(with: .normalClosure, reason: nil)
            openSession.finishTasksAndInvalidate()
        }
        var cipher: KE2EWebSocketCipher?
        do {
            if let pin { cipher = try await KE2ESocketHandshake.begin(ws, inner: inner, api: api, pin: pin) }
            while true {
                let message = try await receive(ws)
                onAlive()   // every message is a sign of life, the server's ping too
                let text: String
                if cipher != nil {
                    guard case .data(let d) = message, case .text(let t) = try cipher!.open(d) else { return .broken }
                    text = t
                } else {
                    guard case .string(let t) = message else { continue }
                    text = t
                }
                guard let o = (try? JSON.parse(text)).map(Lenient.init) else { continue }
                if let seq = o["seq"]?.intValue, let event = o["event"] {
                    do { try await onEvent(seq, TurnEvent.parse(event)) } catch { throw FromCallback(inner: error) }
                } else if o.optBool("done") == true {
                    return .done(next: o.int("next"))
                } else if o["type"]?.text == "gone" {
                    return .gone
                }   // a ping: nothing (onAlive already told)
            }
        } catch let f as FromCallback {
            throw f.inner   // the caller ended the socket (a gap)
        } catch is Silent {
            return .broken   // nothing for KeloTurnSilence.ms: the line is dead
        } catch let closed as LiveClosed {
            return closed.code == 4404 ? .unavailable : .broken
        } catch {
            if error is CancellationError || Task.isCancelled { throw CancellationError() }
            // the upgrade was refused (404 from an older server, 403/502 from a proxy): no socket here
            if let r = ws.response as? HTTPURLResponse, r.statusCode != 101 { return .unavailable }
            return .broken
        }
    }

    /// wss://host/path (ws:// for an http server).
    static func socketURL(_ u: URL) -> URL? {
        var s = u.absoluteString
        if s.hasPrefix("https://") { s = "wss://" + s.dropFirst("https://".count) }
        else if s.hasPrefix("http://") { s = "ws://" + s.dropFirst("http://".count) }
        else { return nil }
        return URL(string: s)
    }
}
