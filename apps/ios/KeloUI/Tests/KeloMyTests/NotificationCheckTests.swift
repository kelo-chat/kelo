import Testing
import Foundation
import KeloCore
import KeloTestSupport
@testable import KeloShared
@testable import KeloMy

/// One notification check at a time (Android NotificationPoller: a Mutex around the check). An overlapping check (the background
/// refresh, the 60 s foreground loop, a silent push) waits for the running one, so an older answer never moves the cursor back and a
/// notification the owner already has is never posted again.
@Suite(.serialized) struct NotificationCheckTests {
    private func page(_ ids: [Int64]) -> String {
        let items = ids.map { #"{"id": \#($0), "type": "reply", "title": "T\#($0)", "body": "", "seen": false, "created_at": 0}"# }
        return #"{"items": [\#(items.joined(separator: ","))], "unseen": \#(ids.count), "last_id": \#(ids.max() ?? 0)}"#
    }

    @MainActor @Test func anOverlappingCheckNeverMovesTheCursorBackOrPostsTwice() async {
        NotificationCheck.centerReachable = false   // no app bundle here: the phone's notification calls are skipped
        let t = RoutedTransport()
        let gate = Gate()
        let prefs = Prefs(defaults: UserDefaults(suiteName: "notify-check-test-\(UUID().uuidString)")!)
        prefs.set("notify.last_posted", 10)
        // The first check's answer is an older snapshot (only 11) that arrives after the second check has moved on. A check that
        // reads the cursor 10 again gets 11 and 12.
        t.on("GET /api/notifications") { call, n in
            if n == 0 { await gate.wait(); return (200, page([11])) }
            if call.query.hasPrefix("after=10&") { return (200, page([11, 12])) }
            return (200, page([12]))
        }
        let api = t.api()

        let first = Task { @MainActor in await NotificationCheck.run(api: api, foreground: false, prefs: prefs) }
        #expect(await eventually { t.count("GET /api/notifications") == 1 })   // the first check is held at its answer
        let second = Task { @MainActor in await NotificationCheck.run(api: api, foreground: false, prefs: prefs) }
        _ = await eventually { t.count("GET /api/notifications") == 2 }   // an overlapping check reads the cursor and asks as well
        await gate.release()
        let posted = await first.value + second.value

        #expect(prefs.int("notify.last_posted") == 12)   // the cursor only moves forward
        #expect(posted == 2)                               // 11 and 12, each posted once
    }
}
