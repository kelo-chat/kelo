import Foundation

/// Paging to the end for lists (Android core/ListPaging.kt). The server reads some lists by a limit only and others by before_id.
public enum ListPaging {
    /// Limit-only lists: the next ask is one page more than the last, nil when the last answer was short (the end).
    public static func nextLimit(asked: Int, got: Int, page: Int) -> Int? {
        got < asked ? nil : asked + page
    }

    /// before_id lists (newest first): the id to ask older rows from, nil when the page was short (the end).
    public static func nextBefore(asked: Int, ids: [Int64]) -> Int64? {
        ids.count < asked ? nil : ids.last
    }
}
