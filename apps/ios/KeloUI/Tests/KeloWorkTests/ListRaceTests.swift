import Testing
import Foundation
import KeloCore
import KeloTestSupport
@testable import KeloShared
@testable import KeloWork

/// A list asked for before the owner changed it, answered after the change: the old answer must not cover the change.
@Suite(.serialized) struct ListRaceTests {
    private static let schedule = #"{"id":3,"name":"아침","prompt":"날씨","kind":"cron","cron":"0 9 * * *","enabled":true}"#
    private static let list = #"{"items":[\#(schedule)],"timezone":"Asia/Seoul"}"#

    /// The list answer and the delete are held by gates; nothing sleeps or times out.
    @MainActor @Test func aSwipedScheduleStaysGoneWhenAListAskedForBeforeTheSwipeAnswersAfterIt() async {
        let t = RoutedTransport()
        let arrived = Gate(), held = Gate(), delete = Gate()
        t.on("GET /api/schedules") { _, n in
            if n == 1 { await arrived.release(); await held.wait() }   // the second ask is the one that is held
            return (200, Self.list)
        }
        t.on("DELETE /api/schedules/3") { _, _ in await delete.wait(); return (200, #"{"ok":true}"#) }
        t.on("GET /api/schedules/archive", #"{"items":[],"keep_days":30}"#)
        let api = t.api()
        let m = WorkModel(api: { api })
        m.loadSchedules()
        await m.settled()
        #expect(m.schedules.data?.items.map(\.id) == [3])
        m.loadSchedules()   // the server's answer is held: it still has the schedule
        await arrived.wait()
        m.archiveSchedule(3)   // gone at once; its delete is held too
        #expect(m.schedules.data?.items.isEmpty == true)
        await held.release()
        await m.settled()
        #expect(m.schedules.data?.items.isEmpty == true)   // the old answer did not bring it back
        await delete.release()
    }
}
