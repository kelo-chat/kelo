package chat.kelo.app.core

/**
 * Paging to the end for lists (the same rule on the iPhone, KeloCore core/ListPaging.swift). The server reads some lists by a
 * limit only and others by before_id; a short answer is the end, so the "more" button goes away.
 */
object ListPaging {
    /** Limit-only lists: the next ask is one page more than the last; null when the last answer was short (the end). */
    fun nextLimit(asked: Int, got: Int, page: Int): Int? = if (got < asked) null else asked + page

    /** before_id lists (newest first): the id to ask older rows from; null when the page was short (the end). */
    fun nextBefore(asked: Int, ids: List<Long>): Long? = if (ids.size < asked) null else ids.lastOrNull()
}
