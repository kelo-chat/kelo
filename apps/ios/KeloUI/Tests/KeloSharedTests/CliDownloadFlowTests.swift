import Testing
import Foundation
import KeloCore
@testable import KeloShared
import KeloTestSupport

// The Claude / Antigravity download follow (brief card 4, I-3 / I-7, review fixes 1-2): polling, failures, delete and cancel, against a
// fake server. A follow ends when the page leaves (stop), and one follow runs per CLI at a time.
/// The JSON object text of a download answer from its fields.
func cliJSON(_ fields: String) -> String { "{\(fields)}" }

@MainActor final class CliViews {
    var seen: [(String, CliDownload, Double)] = []
    var ended = 0
}

/// Scripted clock: the first value is read when the flow starts, then one per good read (`last` is the value of the last read).
final class ScriptedClock: @unchecked Sendable {
    private let lock = NSLock()
    private var values: [Double]
    private(set) var last: Double = 0
    init(_ values: [Double]) { self.values = values }
    func next() -> Double {
        lock.withLock { last = values.isEmpty ? last : values.removeFirst(); return last }
    }
}

@MainActor @Suite struct CliDownloadFlowTests {
    private let readPath = "GET /api/providers/claude/download"
    private let downPath = "DELETE /api/providers/claude/download"
    private let startPath = "POST /api/providers/claude/download"

    private func flow(_ t: RoutedTransport, _ views: CliViews, clock: ScriptedClock? = nil) -> CliDownloadFlow {
        CliDownloadFlow(api: t.api(),
                        onView: { name, d in views.seen.append((name, d, clock?.last ?? 0)) },
                        onEnded: { views.ended += 1 },
                        pollSeconds: 0.01,
                        clock: { clock?.next() ?? 0 })
    }

    @Test func theElapsedLineMovesWithThePoll() async {
        let t = RoutedTransport()
        t.on(readPath) { _, n in
            (200, cliJSON(n < 3 ? #""state":"downloading","can_manage":true,"started_at":10"# : #""state":"ready","can_manage":true,"started_at":10"#))
        }
        let views = CliViews()
        let clock = ScriptedClock([0, 30, 90, 200, 260])   // the first value is read at start
        let f = flow(t, views, clock: clock)
        await f.follow("claude")
        let minutes = views.seen.map { CliDownloadRules.elapsedMinutes(startedAt: $0.1.startedAt, now: $0.2) }
        #expect(minutes == [1, 2, 4, 5])
    }

    @Test func aFailedReadKeepsFollowingAndSaysWhy() async {
        let t = RoutedTransport()
        let gate = Gate()
        t.on(readPath) { _, n in
            if n == 0 { return (200, cliJSON(#""state":"downloading","can_manage":true"#)) }
            if n == 1 { return (500, #"{"detail":"the server is restarting"}"#) }
            await gate.wait()                                              // the read after the failure is held back
            return (200, cliJSON(#""state":"ready","can_manage":true"#))
        }
        let views = CliViews()
        let f = flow(t, views)
        let task = Task { await f.follow("claude") }
        #expect(await eventually { f.text(for: "claude") == "the server is restarting" })   // its reason is shown while it lasts
        #expect(await eventually { t.count(readPath) == 3 })                              // the next read is under way (held back): the follow has not ended
        #expect(f.followerCount == 1)
        await gate.release()
        await task.value
        #expect(t.count(readPath) == 3)
        #expect(views.seen.last?.1.state == "ready")
        #expect(f.text(for: "claude") == "")                                              // the good read cleared the line
    }

    @Test func aConnectionFailureKeepsFollowingToo() async {
        let t = RoutedTransport()
        let gate = Gate()
        t.on(readPath) { _, n in
            if n == 0 { t.down = true; return (200, cliJSON(#""state":"downloading","can_manage":true"#)) }   // then no server answers
            await gate.wait()
            return (200, cliJSON(#""state":"ready","can_manage":true"#))
        }
        let views = CliViews()
        let f = flow(t, views)
        let task = Task { await f.follow("claude") }
        #expect(await eventually { !f.text(for: "claude").isEmpty })     // the reason of the failed read is shown
        #expect(t.count(readPath) == 1)                                  // and no read got through meanwhile: the follow goes on
        t.down = false
        await gate.release()
        await task.value
        #expect(views.seen.last?.1.state == "ready")
        #expect(f.text(for: "claude") == "")
    }

    @Test func aReadThatCannotSucceedEndsTheFollowAndSaysWhy() async {
        let t = RoutedTransport()
        t.on(readPath, 404, #"{"detail":"gone"}"#)
        let views = CliViews()
        let f = flow(t, views)
        await f.follow("claude")
        #expect(t.count(readPath) == 1)
        #expect(f.text(for: "claude") == "gone")
    }

    @Test func oneFollowRunsPerCliEvenWhenAskedTwice() async {
        let t = RoutedTransport()
        t.on(readPath, #"{"state":"downloading","can_manage":true}"#)
        let f = flow(t, CliViews())
        let a = Task { await f.follow("claude") }
        let b = Task { await f.follow("claude") }
        #expect(await eventually { t.count(readPath) >= 2 })
        #expect(f.followerCount == 1)
        f.stop()
        await a.value
        await b.value
    }

    @Test func followingStopsWhenTheScreenCloses() async {
        let t = RoutedTransport()
        t.on(readPath, #"{"state":"downloading","can_manage":true}"#)
        let f = flow(t, CliViews())
        let task = Task { await f.follow("claude") }
        #expect(await eventually { t.count(readPath) >= 2 })
        f.stop()
        let after = t.count(readPath)
        try? await Task.sleep(nanoseconds: 100_000_000)
        #expect(t.count(readPath) <= after + 1)                 // no more reads once the page is gone
        #expect(f.followerCount == 0)
        await task.value
    }

    @Test func aRefusedStartSaysTheServersWordsAndARetryThatWorksClearsIt() async {
        let t = RoutedTransport()
        t.on(startPath) { _, n in
            n == 0 ? (409, #"{"detail":"no"}"#) : n == 1 ? (503, #"{"detail":"busy"}"#) : (202, cliJSON(#""state":"ready","can_manage":true"#))
        }
        t.on(readPath, #"{"state":"ready","can_manage":true}"#)
        let views = CliViews()
        let f = flow(t, views)
        f.start("claude") { _ in }
        await f.jobs.settled()
        #expect(f.text(for: "claude") == "no")
        f.start("claude") { _ in }
        await f.jobs.settled()
        #expect(f.text(for: "claude") == "busy")
        f.start("claude") { _ in }
        await f.jobs.settled()
        #expect(f.text(for: "claude") == "")
        #expect(views.ended == 3)
    }

    @Test func aConsentFirstThenThePageStartsAgain() async {
        let t = RoutedTransport()
        t.on(startPath, 428, #"{"detail":"consent_required:claude"}"#)
        let views = CliViews()
        let f = flow(t, views)
        var asked: [String] = []
        f.start("claude") { asked.append($0) }
        await f.jobs.settled()
        #expect(asked == ["claude"])
        #expect(f.text(for: "claude") == "")
    }

    @Test func aDeleteReadsItsResultInTheFollowedView() async {
        let t = RoutedTransport()
        t.on(downPath, 202, cliJSON(#""ok":true,"download":{"state":"removing","can_manage":true,"login_removed":false}"#))
        t.on(readPath, 200, cliJSON(#""state":"absent","can_manage":true,"login_removed":true,"warning":"Kept the sign-in.""#))
        let views = CliViews()
        let f = flow(t, views)
        f.delete("claude", withLogin: true, mainModel: "MAIN") { _ in }
        await f.jobs.settled()
        #expect(t.calls.contains { $0.method == "DELETE" && $0.query == "login=1" })
        let last = views.seen.last?.1
        #expect(last?.state == "absent")
        #expect(last?.loginRemoved == true)
        #expect(last?.warning == "Kept the sign-in.")
    }

    @Test func aMainModelDeleteRefusalIsTheAppsSentence() async {
        let t = RoutedTransport()
        t.on(downPath, 409, #"{"detail":"main_model_uses_download"}"#)
        let views = CliViews()
        let f = flow(t, views)
        f.delete("claude", withLogin: false, mainModel: "MAIN") { _ in }
        await f.jobs.settled()
        #expect(f.text(for: "claude") == "MAIN")
    }

    @Test func aCancelIsSentWithoutTheSignInFlagAndALateOneIsSaid() async {
        let t = RoutedTransport()
        t.on(downPath, 202, cliJSON(#""ok":true,"download":{"state":"ready","can_manage":true,"cancel_late":true}"#))
        t.on(readPath, #"{"state":"ready","can_manage":true,"cancel_late":true}"#)
        let views = CliViews()
        let f = flow(t, views)
        f.cancel("claude")
        await f.jobs.settled()
        let del = t.calls.first { $0.method == "DELETE" }
        #expect(del?.query == "")
        #expect(views.seen.last.map { CliDownloadRules.lateCancelShown($0.1) } == true)
    }

    // ---- the restart notice (brief restart X-2 / X-4): the work list is read before the confirm when the server restarts on this download

    private let workPath = "GET /api/server-update/work"

    @Test func noRestartMeansNoWorkRequest() async {
        let t = RoutedTransport()
        t.on(workPath, #"{"items":[],"within":0}"#)
        let views = CliViews()
        let f = flow(t, views)
        f.askFor("claude", CliDownload(state: "absent", canManage: true, restart: false))
        #expect(f.work?.name == "claude")
        #expect(f.work?.look == .notAsked)
        #expect(t.count(workPath) == 0)
    }

    @Test func aRestartReadsTheWorkWithTheMeasuredWindow() async {
        let t = RoutedTransport()
        var within: String?
        t.on(workPath) { c, _ in within = c.query; return (200, #"{"items":[{"kind":"chat","name":"Ana","state":"running"}],"within":412}"#) }
        let f = flow(t, CliViews())
        f.askFor("claude", CliDownload(state: "absent", canManage: true, took: 412.5, restart: true))
        #expect(await eventually { f.work?.look == .loaded([WorkItem(kind: "chat", name: "Ana", state: "running")]) })
        #expect(within == "within=412")
    }

    @Test func aRestartWithNoMeasureAsksWithinZero() async {
        let t = RoutedTransport()
        var within: String?
        t.on(workPath) { c, _ in within = c.query; return (200, #"{"items":[],"within":0}"#) }
        let f = flow(t, CliViews())
        f.askFor("claude", CliDownload(state: "absent", canManage: true, took: nil, restart: true))
        #expect(await eventually { f.work?.look == .loaded([]) })
        #expect(within == "within=0")
    }

    @Test func anUnreadableWorkListSaysSoAndTheButtonSaysAnyway() async {
        let t = RoutedTransport()
        t.on(workPath, 500, #"{"detail":"the server is restarting"}"#)
        let f = flow(t, CliViews())
        f.askFor("claude", CliDownload(state: "absent", canManage: true, restart: true))
        #expect(await eventually { f.work?.look == .unknown })
        #expect(CliRestartRules.anyway(f.work!.look))

        let t2 = RoutedTransport()
        t2.on(workPath, 403, #"{"detail":"owner only"}"#)
        let f2 = flow(t2, CliViews())
        f2.askFor("claude", CliDownload(state: "absent", canManage: true, restart: true))
        #expect(await eventually { f2.work?.look == .unknown })
    }

    @Test func askingAgainReplacesTheLook() async {
        let t = RoutedTransport()
        t.on(workPath, #"{"items":[{"kind":"background","name":"Sync","state":"running"}],"within":0}"#)
        let f = flow(t, CliViews())
        f.askFor("claude", CliDownload(state: "absent", canManage: true, restart: true))
        #expect(await eventually { f.work?.look == .loaded([WorkItem(kind: "background", name: "Sync", state: "running")]) })
        f.askFor("agy", CliDownload(state: "absent", canManage: true, restart: false))
        #expect(f.work?.name == "agy")
        #expect(f.work?.look == .notAsked)
    }
}
