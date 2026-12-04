import Foundation
import Network
import Testing
@testable import KeloCore

/// One scripted socket call: the (seq, event) pairs it gives, then how it ends (nil = waits until cancelled).
private struct Sock { var events: [(Int, TurnEvent)]; var end: SocketEnd? }

private final class SocketFakeApi: TurnApi, @unchecked Sendable {
    let socks: Box<[Sock]>
    let socketAfters = Box<[Int]>([])
    let polls = Box<[Int]>([])
    let stopped = Box<[String]>([])
    let hanging = Box(false)

    init(_ script: [Sock]) { socks = Box(script) }
    func start(text: String, timezone: String) async throws -> String { "t1" }
    func poll(id: String, after: Int) async throws -> TurnPoll {
        polls.update { $0.append(after) }
        return TurnPoll(events: [], next: after, done: true)
    }
    func stop(id: String) async throws { stopped.update { $0.append(id) } }
    func socket(id: String, after: Int, onAlive: @escaping @Sendable () -> Void, onEvent: @Sendable (Int, TurnEvent) async throws -> Void) async throws -> SocketEnd {
        socketAfters.update { $0.append(after) }
        // no open call here: the real socket reports its open itself (TurnSocket.run); this fake reports messages only
        var next: Sock?
        socks.update { if !$0.isEmpty { next = $0.removeFirst() } }
        guard let s = next else { return .broken }
        for (n, e) in s.events { try await onEvent(n, e) }
        guard let end = s.end else {
            hanging.value = true
            while true { try await Task.sleep(nanoseconds: 1_000_000_000) }
        }
        return end
    }
}

/// Socket tests share the one SocketGate: run one after the other.
@Suite(.serialized) struct TurnSocketTests {
    let now = Box<Int64>(1_000_000)
    let sleeps = Box<[UInt64]>([])
    init() { SocketGate.reset() }
    func follower(_ api: TurnApi) -> TurnFollower {
        TurnFollower(api: api, clock: { [now] in now.value }) { [sleeps] ms in sleeps.update { $0.append(ms) } }
    }
    func ev(_ n: Int) -> (Int, TurnEvent) { (n, .text("e\(n)")) }
    func run(_ f: TurnFollower) async throws -> [TurnEvent] {
        let seen = Box<[TurnEvent]>([])
        try await f.follow(id: "t1") { e in seen.update { $0.append(e) } }
        return seen.value
    }

    @Test func socketGivesAllEventsAndNeverPolls() async throws {
        let api = SocketFakeApi([Sock(events: [ev(0), ev(1), ev(2)], end: .done(next: 3))])
        let seen = try await run(follower(api))
        #expect(seen == [.text("e0"), .text("e1"), .text("e2")])
        #expect(api.polls.value.isEmpty)
    }

    @Test func reconnectsFromTheLastEvent() async throws {
        let api = SocketFakeApi([Sock(events: [ev(0), ev(1)], end: .broken), Sock(events: [ev(2)], end: .done(next: 3))])
        let seen = try await run(follower(api))
        #expect(api.socketAfters.value == [0, 2])
        #expect(seen == [.text("e0"), .text("e1"), .text("e2")])
        #expect(api.polls.value.isEmpty)
    }

    @Test func threeBreaksWithoutEventsFallBackToPollAndBlockSockets() async throws {
        let api = SocketFakeApi(Array(repeating: Sock(events: [], end: .broken), count: 3))
        _ = try await run(follower(api))
        #expect(api.socketAfters.value == [0, 0, 0])
        #expect(api.polls.value == [0])
        _ = try await run(follower(api))   // sockets are skipped now
        #expect(api.socketAfters.value.count == 3)
        #expect(api.polls.value == [0, 0])
        now.value += SocketGate.blockMs   // and tried again later
        _ = try await run(follower(api))
        #expect(api.socketAfters.value.count == 6)
    }

    @Test func unavailablePollsAtOnceWithoutBlocking() async throws {
        let api = SocketFakeApi([Sock(events: [], end: .unavailable)])
        _ = try await run(follower(api))
        #expect(api.polls.value == [0])
        #expect(SocketGate.isOpen(now.value))
    }

    @Test func aGapCountsAsABreak() async throws {
        let api = SocketFakeApi([Sock(events: [ev(0), ev(2)], end: .done(next: 3)), Sock(events: [ev(1), ev(2)], end: .done(next: 3))])
        let seen = try await run(follower(api))
        #expect(api.socketAfters.value == [0, 1])
        #expect(seen == [.text("e0"), .text("e1"), .text("e2")])
    }

    @Test func goneIsA404() async throws {
        let api = SocketFakeApi([Sock(events: [], end: .gone)])
        let f = follower(api)
        do { _ = try await run(f); Issue.record("no error") } catch let e as ApiError { #expect(e.status == 404) }
        #expect(api.polls.value.isEmpty)
    }

    @Test func cancellingDuringTheSocketStopsTheTurn() async throws {
        let api = SocketFakeApi([Sock(events: [ev(0)], end: nil)])
        let f = follower(api)
        let task = Task { try await f.follow(id: "t1") { _ in } }
        while !api.hanging.value { try await Task.sleep(nanoseconds: 5_000_000) }
        task.cancel()
        await #expect(throws: CancellationError.self) { try await task.value }
        #expect(api.stopped.value == ["t1"])
    }

    @Test func aBreakWhileAwayDoesNotCountOrBlockSockets() async throws {
        let api = SocketFakeApi([
            Sock(events: [], end: .broken), Sock(events: [], end: .broken),
            Sock(events: [], end: .broken), Sock(events: [], end: .broken),
            Sock(events: [ev(0)], end: .done(next: 1)),
        ])
        let seen = Box<[TurnEvent]>([])
        let f = TurnFollower(api: api, clock: { [now] in now.value }, visible: { false }) { [sleeps] ms in sleeps.update { $0.append(ms) } }
        try await f.follow(id: "t1") { e in seen.update { $0.append(e) } }
        #expect(api.socketAfters.value.count == 5)   // kept using the socket
        #expect(api.polls.value.isEmpty)
        #expect(SocketGate.isOpen(now.value))        // never blocked
        #expect(seen.value == [.text("e0")])
    }

    @Test func aGoneAfterABreakEndsAway() async throws {
        let api = SocketFakeApi([Sock(events: [ev(0)], end: .broken), Sock(events: [], end: .gone)])
        let end = try await TurnFollower(api: api, clock: { [now] in now.value }) { [sleeps] ms in sleeps.update { $0.append(ms) } }
            .follow(id: "t1") { _ in }
        #expect(end == .endedAway)
    }

    @Test func theLineGoesDownOnABreakAndUpOnTheNextSignOfLife() async throws {
        let api = SocketFakeApi([Sock(events: [], end: .broken), Sock(events: [], end: .done(next: 0))])
        let calls = Box<[String]>([])
        let line = FollowLine(down: { calls.update { $0.append("down") } }, up: { calls.update { $0.append("up") } })
        let f = TurnFollower(api: api, clock: { [now] in now.value }, line: line) { [sleeps] ms in sleeps.update { $0.append(ms) } }
        try await f.follow(id: "t1") { _ in }
        #expect(calls.value == ["down", "up"])
    }

    @Test func aStaleSocketIsReopenedOnWakeWithoutCountingATry() async throws {
        let api = SocketFakeApi([Sock(events: [ev(0)], end: nil), Sock(events: [ev(1)], end: .done(next: 2))])
        let wakes = WakeSignal()
        let seen = Box<[TurnEvent]>([])
        let f = TurnFollower(api: api, clock: { [now] in now.value }, wake: { await wakes.next() }) { [sleeps] ms in sleeps.update { $0.append(ms) } }
        let task = Task { try await f.follow(id: "t1") { e in seen.update { $0.append(e) } } }
        for _ in 0..<300 where !api.hanging.value { try await Task.sleep(nanoseconds: 5_000_000) }
        now.value += TurnFollower.staleOnWakeMs + 1   // no sign of life for longer than a server ping interval
        for _ in 0..<300 where api.socketAfters.value.count < 2 && !task.isCancelled {
            wakes.wake()   // a wake that comes before the waiter is ready is not kept: it is repeated
            try await Task.sleep(nanoseconds: 10_000_000)
        }
        let end = try await task.value
        #expect(end == .done)
        #expect(api.socketAfters.value == [0, 1])     // reopened from the last event
        #expect(seen.value == [.text("e0"), .text("e1")])
        #expect(api.polls.value.isEmpty)
    }

    @Test func aFreshSocketIsNotReopenedOnWake() async throws {
        let api = SocketFakeApi([Sock(events: [ev(0)], end: nil)])
        let wakes = WakeSignal()
        let f = TurnFollower(api: api, clock: { [now] in now.value }, wake: { await wakes.next() }) { [sleeps] ms in sleeps.update { $0.append(ms) } }
        let task = Task { try await f.follow(id: "t1") { _ in } }
        for _ in 0..<300 where !api.hanging.value { try await Task.sleep(nanoseconds: 5_000_000) }
        for _ in 0..<5 {
            wakes.wake()
            try await Task.sleep(nanoseconds: 10_000_000)
        }
        #expect(api.socketAfters.value == [0])
        task.cancel()
        await #expect(throws: CancellationError.self) { try await task.value }
    }

    /// Away: a broken socket is not followed again at once; the next socket waits for the app to come back.
    @Test func aBreakWhileAwayWaitsForTheWakeBeforeTheNextSocket() async throws {
        let api = SocketFakeApi([Sock(events: [], end: .broken), Sock(events: [ev(0)], end: .done(next: 1))])
        let wakes = WakeSignal()
        let seen = Box<[TurnEvent]>([])
        let f = TurnFollower(api: api, clock: { [now] in now.value }, visible: { false }, wake: { await wakes.next() }) { [sleeps] ms in sleeps.update { $0.append(ms) } }
        let task = Task { try await f.follow(id: "t1") { e in seen.update { $0.append(e) } } }
        for _ in 0..<50 { try await Task.sleep(nanoseconds: 10_000_000) }
        #expect(api.socketAfters.value == [0])          // no second socket, no timer
        #expect(sleeps.value.isEmpty)
        for _ in 0..<300 where api.socketAfters.value.count < 2 {
            wakes.wake()
            try await Task.sleep(nanoseconds: 10_000_000)
        }
        #expect(try await task.value == .done)
        #expect(seen.value == [.text("e0")])
        #expect(api.polls.value.isEmpty)
    }

    /// The return reopens a stale socket once; a second wake right after (the reopened socket has not spoken yet) does not cut it again.
    @Test func aSecondWakeRightAfterAReopenDoesNotCutTheFreshSocket() async throws {
        let api = SocketFakeApi([Sock(events: [ev(0)], end: nil), Sock(events: [], end: nil)])
        let wakes = WakeSignal()
        let f = TurnFollower(api: api, clock: { [now] in now.value }, wake: { await wakes.next() }) { [sleeps] ms in sleeps.update { $0.append(ms) } }
        let task = Task { try await f.follow(id: "t1") { _ in } }
        for _ in 0..<300 where !api.hanging.value { try await Task.sleep(nanoseconds: 5_000_000) }
        now.value += TurnFollower.staleOnWakeMs + 1
        for _ in 0..<300 where api.socketAfters.value.count < 2 {
            wakes.wake()
            try await Task.sleep(nanoseconds: 10_000_000)
        }
        try await Task.sleep(nanoseconds: 50_000_000)   // the reopened socket is up and waiting
        wakes.wake()                                    // a second return, the same clock: the socket is not stale
        try await Task.sleep(nanoseconds: 100_000_000)
        #expect(api.socketAfters.value == [0, 1])
        task.cancel()
        await #expect(throws: CancellationError.self) { try await task.value }
    }

    /// A long-poll on a dead line is cut by the return and made again at once, without counting a try or waiting.
    @Test func aLongPollOnADeadLineIsCutByAWakeWithoutCountingATry() async throws {
        let api = HangingPollApi()
        let wakes = WakeSignal()
        let sleeps = Box<[UInt64]>([])
        let f = TurnFollower(api: api, clock: { [now] in now.value }, wake: { await wakes.next() }) { ms in sleeps.update { $0.append(ms) } }
        let task = Task { try await f.follow(id: "t1") { _ in } }
        for _ in 0..<300 where api.polls.value.count < 1 { try await Task.sleep(nanoseconds: 5_000_000) }
        now.value += TurnFollower.staleOnWakeMs + 1
        for _ in 0..<300 where api.polls.value.count < 2 {
            wakes.wake()
            try await Task.sleep(nanoseconds: 10_000_000)
        }
        #expect(try await task.value == .done)
        #expect(api.polls.value == [0, 0])
        #expect(sleeps.value.isEmpty)
    }

    /// The line is cleared by the socket opening (a sign of life), before any message comes. Driven through the real socket against a
    /// loopback server that completes the WebSocket upgrade and then sends nothing (its first ping comes up to 25 s later).
    @Test func aSocketThatOpensClearsTheLineBeforeAnyMessage() async throws {
        let server = try SilentWebSocketServer()
        defer { server.close() }
        let api = KeloApi(baseUrl: "http://127.0.0.1:\(server.port)", token: "t")
        let opened = Box(0)
        let task = Task { try await TurnSocket(api: api).run(id: "t1", after: 0, onAlive: { opened.update { $0 += 1 } }) { _, _ in } }
        for _ in 0..<300 where opened.value < 1 { try await Task.sleep(nanoseconds: 10_000_000) }
        #expect(opened.value == 1)   // the open itself, with no message yet
        task.cancel()
    }

    @Test func aSilentSocketIsBrokenAfterSilenceMs() {
        let limit = Int64(KeloTurnSilence.ms)
        #expect(!SocketWatch.isSilent(lastAt: 0, now: limit))
        #expect(SocketWatch.isSilent(lastAt: 0, now: limit + 1))
    }
}

/// A loopback WebSocket server: it completes the upgrade and then sends nothing (a reply's socket before its first ping).
final class SilentWebSocketServer: @unchecked Sendable {
    private let listener: NWListener
    private let lock = NSLock()
    private var conns: [NWConnection] = []
    private(set) var port: UInt16 = 0

    init() throws {
        let params = NWParameters.tcp
        params.defaultProtocolStack.applicationProtocols.insert(NWProtocolWebSocket.Options(.version13), at: 0)
        listener = try NWListener(using: params)
        let ready = DispatchSemaphore(value: 0)
        listener.stateUpdateHandler = { if case .ready = $0 { ready.signal() } }
        listener.newConnectionHandler = { [weak self] conn in
            self?.lock.withLock { self?.conns.append(conn) }
            conn.start(queue: .global())
        }
        listener.start(queue: .global())
        _ = ready.wait(timeout: .now() + 5)
        port = listener.port?.rawValue ?? 0
    }

    func close() {
        listener.cancel()
        lock.withLock { conns.forEach { $0.cancel() } }
    }
}

/// No socket here; the first long-poll hangs on a dead line until it is cut, the next answers.
private final class HangingPollApi: TurnApi, @unchecked Sendable {
    let polls = Box<[Int]>([])
    func start(text: String, timezone: String) async throws -> String { "t1" }
    func stop(id: String) async throws {}
    func poll(id: String, after: Int) async throws -> TurnPoll {
        let n = polls.value.count
        polls.update { $0.append(after) }
        if n == 0 { while true { try await Task.sleep(nanoseconds: 5_000_000) } }
        return TurnPoll(events: [.text("ok")], next: 1, done: true)
    }
}

@Suite struct ReconnectRulesTests {
    @Test func theLineShowsOnlyOnScreenAfterItWasDownForNoticeMs() {
        #expect(ReconnectRules.noticeAfterMs == 15_000)
        #expect(!ReconnectRules.showLine(downSince: nil, visible: true, now: 100_000))
        #expect(!ReconnectRules.showLine(downSince: 0, visible: true, now: 14_999))
        #expect(ReconnectRules.showLine(downSince: 0, visible: true, now: 15_000))
        #expect(!ReconnectRules.showLine(downSince: 0, visible: false, now: 60_000))
    }
}
