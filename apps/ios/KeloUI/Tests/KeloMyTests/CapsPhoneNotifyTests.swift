import Foundation
import Testing
import KeloCore
@testable import KeloMy

struct CapsPhoneNotifyTests {
    @Test func notificationBodyIsKeptWholeAndAsWritten() {
        let raw = [
            "## First **line**",
            "- [Second](https://example.com) " + String(repeating: "a", count: 600),
            "```",
            "let x = snake_case",
            "```",
            "Third " + String(repeating: "b", count: 700),
        ].joined(separator: "\n")
        #expect(NotifyRules.bodyText(title: "T", body: raw) == raw)                 // marks and code kept, nothing cut
        #expect(NotifyRules.bodyText(title: "Done", body: "") == "Done")           // no body: the title
    }

    @Test func contacts15NumbersAndCalendar4500EventsWith2000CharNotesWhole() {
        let phones = (1...15).map { (String(format: "0100000%04d", $0), "mobile") }
        let emails = (1...15).map { "u\($0)@example.com" }
        let body = ContactRules.body([ContactRow(name: "Name", phones: phones, emails: emails)], device: "iPhone")
        let c = body["items"]?.arrayValue?.first
        #expect(c?["phones"]?.arrayValue?.count == 15)
        #expect(c?["emails"]?.arrayValue?.count == 15)

        let zone = TimeZone(identifier: "Asia/Seoul")!
        let rows: [PhoneEvent] = (1...4500).map { i in
            let s = 1_700_000_000.0 + Double(i * 60)
            let notes = i == 1 ? String(repeating: "n", count: 2000) : ""
            return PhoneEvent(id: "EV-\(i)", title: "Event \(i)", start: s, end: s + 30.0, allDay: false, notes: notes)
        }
        let cleaned = PhoneCalendarRules.clean(rows, zone: zone)
        #expect(cleaned.count == 4500)
        #expect(cleaned[0]["notes"]?.stringValue?.count == 2000)
    }

    /// Answers like the server (api/notifications.py + activity.py): newest first by default, oldest first with order=asc.
    final class ServerLikeTransport: HTTPTransport, @unchecked Sendable {
        var paths: [String] = []
        let ids: [Int64]
        init(ids: [Int64]) { self.ids = ids }
        func send(_ request: URLRequest) async throws -> (Int, Data) {
            let path = request.url.map { $0.path + ($0.query.map { "?\($0)" } ?? "") } ?? ""
            paths.append(path)
            let query = URLComponents(string: "https://k.example" + path)?.queryItems ?? []
            func value(_ name: String) -> String? { query.first(where: { $0.name == name })?.value }
            let after = value("after").flatMap(Int64.init) ?? 0
            let limit = value("limit").flatMap(Int.init) ?? 50
            let above = ids.filter { $0 > after }
            let rows = (value("order") == "asc" ? above.sorted() : above.sorted(by: >)).prefix(limit)
            let items = rows.map { id in
                #"{"id":\#(id),"type":"task_done","title":"T\#(id)","body":"B\#(id)","seen":false}"#
            }.joined(separator: ",")
            let json = #"{"items":[\#(items)],"unseen":0,"last_id":\#(ids.max() ?? 0)}"#
            return (200, Data(json.utf8))
        }
        func stream(_ request: URLRequest) async throws -> (Int, AsyncThrowingStream<UInt8, Error>) { fatalError() }
        func streamExchange(_ request: URLRequest) async throws -> (Int, [String: String], AsyncThrowingStream<UInt8, Error>) { fatalError() }
        func upload(_ request: URLRequest, body: HTTPUploadBody, progress: (@Sendable (Int64, Int64) -> Void)?) async throws -> HTTPReply { fatalError() }
    }

    @Test func cursorPagingFetchesAll130NewNotesOldestFirstOver3Pages() async {
        let tr = ServerLikeTransport(ids: (11...140).map { Int64($0) })
        let api = KeloApi(baseUrl: "https://k.example", token: "t", transport: tr, acceptLanguage: { "" }, appHeader: "ios/1.0")
        var posted: [Int64] = []
        let cursor = await NotePolling.fetchAll(api: api, lastPosted: 10) { items in
            posted.append(contentsOf: NotifyRules.fresh(items, lastPosted: 10).map(\.id))
        }
        #expect(tr.paths == [
            "/api/notifications?after=10&limit=50&order=asc",
            "/api/notifications?after=60&limit=50&order=asc",
            "/api/notifications?after=110&limit=50&order=asc",
        ])
        #expect(posted == (11...140).map { Int64($0) })   // every note above 10, none skipped
        #expect(cursor == 140)
    }

    @Test func settledChunksPages200AtATime() {
        let ids = (1...250).map { "ap\($0)" }
        let chunks = NotifyRules.settledChunks(ids)
        #expect(chunks.count == 2)
        #expect(chunks[0].count == 200)
        #expect(chunks[1].count == 50)
    }
}
