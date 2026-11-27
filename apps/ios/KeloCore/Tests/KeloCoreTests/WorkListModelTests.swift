import Testing
import Foundation
@testable import KeloCore

// The running-work list of the restart notice (brief restart X-0 / X-3): GET /api/server-update/work, owner only.
@Suite struct WorkListModelTests {
    @Test func theListReadsItsItemsAndTheWindow() throws {
        let l = try JSONDecoder().decode(WorkList.self, from: Data("""
        {"items":[{"kind":"chat","name":"Ana","state":"running","at":1790000000.5,"ref":"t1","of":""},
                  {"kind":"approval","name":"Pay","state":"waiting_owner","at":1790000100,"ref":"a1","of":"Run 2"}],
         "within":412.5}
        """.utf8))
        #expect(l.items.count == 2)
        #expect(l.items[0].kind == "chat")
        #expect(l.items[0].name == "Ana")
        #expect(l.items[0].state == "running")
        #expect(l.items[0].at == 1790000000.5)
        #expect(l.items[1].of == "Run 2")
        #expect(l.within == 412.5)
    }

    @Test func aMissingAtIsNilAndAMissingListIsEmpty() throws {
        let w = try JSONDecoder().decode(WorkItem.self, from: Data(#"{"kind":"job","name":"Sync","state":"starts"}"#.utf8))
        #expect(w.at == nil)
        #expect(w.ref == "")
        let l = try JSONDecoder().decode(WorkList.self, from: Data(#"{"within":0}"#.utf8))
        #expect(l.items.isEmpty)
    }
}
