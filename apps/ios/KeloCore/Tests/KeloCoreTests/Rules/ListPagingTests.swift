import Foundation
import Testing
@testable import KeloCore

/// Lists that page to the end (Android core/ListPagingTest.kt): a limit-only list asks one more page each time, a before_id list asks
/// older rows from its last id.
@Suite struct ListPagingTests {
    @Test func aFullPageAsksOneMorePage() {
        #expect(ListPaging.nextLimit(asked: 20, got: 20, page: 20) == 40)
    }

    @Test func aShortPageIsTheEnd() {
        #expect(ListPaging.nextLimit(asked: 20, got: 7, page: 20) == nil)
    }

    @Test func aLimitListReachesTheEnd() {
        let runs = Array((1...45).reversed())            // newest first, as the server returns them
        var asked = 20
        var got = Array(runs.prefix(asked))
        while let next = ListPaging.nextLimit(asked: asked, got: got.count, page: 20) {
            asked = next
            got = Array(runs.prefix(asked))
        }
        #expect(got == runs)
    }

    @Test func aBeforeIdListReachesTheEnd() {
        let payments = Array((1...45).reversed()).map(Int64.init)
        var all: [Int64] = []
        var before: Int64? = nil
        while true {
            let page = payments.filter { before == nil || $0 < before! }.prefix(20).map { $0 }
            all += page
            guard let next = ListPaging.nextBefore(asked: 20, ids: page) else { break }
            before = next
        }
        #expect(all == payments)
    }

    @Test func aShortBeforeIdPageIsTheEnd() {
        #expect(ListPaging.nextBefore(asked: 20, ids: [5, 4]) == nil)
    }
}
