package chat.kelo.app.chat

import chat.kelo.app.Caches
import chat.kelo.app.core.ApiError
import kotlin.coroutines.cancellation.CancellationException
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch

/** The stored messages: the newest page, older pages, and noticing that another phone talked to the same assistant. */
internal class ChatHistory(private val host: ChatHost, private val sync: ChatSync, kept: List<StoredMessage>?) {
    /** The newest stored message seen (0 = none yet): a different one on the server means news */
    var lastId = kept?.lastOrNull()?.id ?: 0L

    // ---- history
    fun reload() {
        host.scope.launch { refreshing { reloadNow() } }
    }

    /**
     * Loads the newest page. [afterReply]: a reply just ended; its rows are on screen (text, tool chips, pictures) and each message
     * is swapped for its stored version in place ([mergeStored]): the tidier stored text, the answer buttons and cards, the stored
     * pictures; the rest of the list (chips, cards of the turn, scroll position) stays as it is.
     * [keepRows]: the news check while the newest page is on screen; the rows that are not messages (browser and phone cards, chips,
     * approvals) stay where they are ([refreshNewest]). Without a shown message on the page it is a full load.
     */
    suspend fun reloadNow(afterReply: Boolean = false, keepRows: Boolean = false) {
        val api = host.api()
        val ms = api.get<List<StoredMessage>>("/api/messages?limit=${ChatViewModel.PAGE}")
        host.sessions.keep(api, Caches.MESSAGES, ms)
        if (host.state.value.busy) return   // a reply started meanwhile: its own items are on screen
        syncViews(api)
        if (host.state.value.busy) return   // a send or a reply started while the views were asked for: its bubble has no stored id yet, so this page must not replace the list
        lastId = ms.lastOrNull()?.id ?: 0
        // the client ids of the owner's messages the server has: a red row whose id is among them was delivered
        val delivered = ms.mapNotNullTo(HashSet()) { it.clientMessageId?.takeIf { id -> id.isNotEmpty() } }
        // the same rows (same keys) as the kept ones: the list updates in place, nothing jumps
        host.state.update {
            val kept = if (keepRows) refreshNewest(it.items, ms.map(::toChatItem)) else null
            it.copy(items = keepSendRows(it.items, withViews(kept ?: if (afterReply) mergeStored(it.items, ms.map(::toChatItem)) else ms.map(::toChatItem)), delivered),
            loaded = true, hasOlder = if (afterReply || kept != null) it.hasOlder else ms.size >= ChatViewModel.PAGE, offline = false,
            hasNewer = if (afterReply) it.hasNewer else false,
            secrets = chat.kelo.app.chat.vault.SecretRules.settled(it.secrets)) }
        sync.loadFollowupsNow()
        sync.refreshSecretsNow()
        sync.refreshAsks(force = true)   // a location card still waiting (it is not a stored message) comes back at the end
    }

    private fun mergeStored(shown: List<ChatItem>, stored: List<ChatItem>): List<ChatItem> = mergeStoredRows(shown, stored)

    /**
     * A send that did not reach the server keeps its row (its 다시 시도, or the note that it may have been sent) through a reload. The row
     * goes only when the server has the message with the row's client id ([delivered]); a text match is never enough (two sends of the
     * same text are two messages).
     */
    private fun keepSendRows(before: List<ChatItem>, after: List<ChatItem>, delivered: Set<String>): List<ChatItem> {
        val keep = before.filter { r ->
            val ref = sendRefOf(r)
            // a stored message whose answer could not start keeps its row until the answer starts (its retry)
            val gone = ref != null && ref.sendId in delivered && (r as? ChatItem.Error)?.error !is ChatError.StoredNoReply
            ref != null && after.none { it.key == r.key } && !gone
        }
        return after + keep
    }

    /** The server's views (the browser tabs and the phone the chat shows, GET /api/chat/views): fetched when they changed since [viewsVersion]. */
    private var viewsVersion = -1L
    private var views: List<ChatViewItem>? = null   // null: nothing fetched yet, or an older server without the route
    private var viewsAt = 0.0

    /** Fetches the views; true when they changed. An older server (no such route) leaves the cards as they are. */
    private suspend fun syncViews(api: chat.kelo.app.core.KeloApi): Boolean {
        return try {
            val a = api.get<ChatViewsAnswer>("/api/chat/views?since=$viewsVersion")
            viewsAt = a.at
            if (a.unchanged) return false
            views = a.items
            viewsVersion = a.version
            true
        } catch (e: CancellationException) {
            throw e
        } catch (_: Exception) {
            false
        }
    }

    /** The rows with the server's views applied (see [applyViews]); the rows as they are while nothing was fetched. */
    private fun withViews(items: List<ChatItem>, insert: Boolean = true): List<ChatItem> =
        views?.let { applyViews(items, it, viewsAt, insert) } ?: items

    /** Runs a refresh; a server that cannot be reached leaves what is shown and only marks it as possibly old. */
    private suspend fun refreshing(block: suspend () -> Unit) {
        try {
            block()
            if (host.state.value.offline) host.state.update { it.copy(offline = false) }
        } catch (e: CancellationException) {
            throw e
        } catch (e: ApiError) {
            if (!e.isUnauthorized) host.state.update { it.copy(offline = true) }
        } catch (e: Exception) {
            host.state.update { it.copy(offline = true) }
        }
    }

    /** Older messages when the list is scrolled to its top (before_id). */
    fun loadOlder() {
        val s = host.state.value
        if (!s.hasOlder || s.loadingOlder) return
        val first = s.items.firstNotNullOfOrNull { (it as? ChatItem.Msg)?.id } ?: return
        host.state.update { it.copy(loadingOlder = true) }
        host.scope.launch {
            try {
                val ms = host.api().get<List<StoredMessage>>("/api/messages?limit=${ChatViewModel.PAGE}&before_id=$first")
                host.state.update { st ->
                    val known = st.items.mapTo(HashSet()) { it.key }
                    st.copy(items = ms.map(::toChatItem).filter { it.key !in known } + st.items, hasOlder = ms.size >= ChatViewModel.PAGE)
                }
            } catch (_: ApiError) {
            } finally {
                host.state.update { it.copy(loadingOlder = false) }
            }
        }
    }

    /**
     * Opens the chat at message [id] (a search result, a notification). Already in the list: nothing to fetch ([ChatSearchRules.anchor]).
     * Otherwise its window (GET /api/messages/around) replaces the list, and the newest page comes back once the reader gets there.
     * Returns [OpenAt.Shown] when the message is on screen; [OpenAt.Missing] when it is unknown or hidden, or the server did not answer
     * (the list stays); [OpenAt.Later] while a reply is written into the list: the caller asks again once the reply has ended.
     */
    suspend fun openAt(id: Long): OpenAt {
        val shown = host.state.value
        if (ChatSearchRules.anchor(shown.items.mapNotNull { (it as? ChatItem.Msg)?.id }, id) == ChatSearchRules.Anchor.Loaded) return OpenAt.Shown
        if (shown.busy) return OpenAt.Later   // a reply is being written into the list: it stays as it is
        val window = try {
            host.api().get<List<StoredMessage>>(ChatSearchRules.aroundPath(id))
        } catch (e: CancellationException) {
            throw e
        } catch (_: Exception) {
            return OpenAt.Missing
        }
        if (ChatSearchRules.anchor(window.map { it.id }, id) == ChatSearchRules.Anchor.Missing) return OpenAt.Missing
        if (host.state.value.busy) return OpenAt.Later   // a send started while the window was fetched: the list stays as it is
        host.state.update { it.copy(items = window.map(::toChatItem), hasOlder = true, hasNewer = true, loaded = true) }
        sync.loadFollowupsNow()
        return OpenAt.Shown
    }

    /**
     * The end of a search window came into view: the messages after its newest one, a page at a time (GET /api/messages/around, n =
     * [ChatSearchRules.NEWER_PAGE]), appended in order without repeats. A short page means the newest message is in, and the window is
     * then the normal history again. A failing server keeps the window and marks the list as possibly old (the iPhone does the same).
     */
    fun loadNewer() {
        val s = host.state.value
        if (!s.hasNewer || s.loadingNewer || s.busy) return
        val last = s.items.mapNotNull { (it as? ChatItem.Msg)?.id }.lastOrNull() ?: return
        host.state.update { it.copy(loadingNewer = true) }
        host.scope.launch {
            try {
                refreshing {
                    val ms = host.api().get<List<StoredMessage>>(ChatSearchRules.aroundPath(last, ChatSearchRules.NEWER_PAGE))
                    val w = ChatSearchRules.newer(ms, last)
                    host.state.update { st ->
                        val known = st.items.mapTo(HashSet()) { it.key }
                        st.copy(items = st.items + w.rows.map(::toChatItem).filter { it.key !in known }, hasNewer = w.more)
                    }
                }
            } finally {
                host.state.update { it.copy(loadingNewer = false) }
            }
        }
    }

    /** Back to the newest page (the window's bottom, or before a message is sent from it). Failing, the window stays. */
    suspend fun toNewest() {
        try {
            reloadNow()
        } catch (e: CancellationException) {
            throw e
        } catch (_: Exception) {
        }
    }

    /** Another phone may have talked to the same assistant: while idle and in view, reload when the newest message changed. */
    suspend fun checkForNews() {
        if (host.state.value.hasNewer) return   // a search window stays; its end loads what is newer
        if (host.state.value.busy) { addNewerReplies(); return }   // a reply runs: what else came in goes in before its bubble
        refreshing {
            val api = host.api()
            val viewsChanged = syncViews(api)
            val ms = api.get<List<StoredMessage>>("/api/messages?limit=1")
            if ((ms.lastOrNull()?.id ?: 0) != lastId && !host.state.value.busy) {
                host.stir()   // a new message came in: the character wakes up
                reloadNow(keepRows = true)   // the cards of the replies on screen stay (a message stored after a reply is no reason to drop them)
            } else if (viewsChanged && !host.state.value.busy) {
                host.state.update { it.copy(items = withViews(it.items)) }   // a tab or the phone was shown or closed on the server
            }
        }
    }

    /**
     * While a reply runs, the stored replies newer than the newest message in the list (another phone's, a follow-up, a reply that ended
     * while the app was away) go in before the live bubble, so they are not missing until the reply ends. The end of the reply reloads
     * the list as usual.
     */
    private suspend fun addNewerReplies() {
        val known = host.state.value.items.mapNotNull { (it as? ChatItem.Msg)?.id }.maxOrNull() ?: 0L   // the user's own bubbles have no id yet
        val newer = try {
            host.api().get<List<StoredMessage>>("/api/messages?limit=${ChatViewModel.PAGE}").filter { it.id > known && it.role != "user" }
        } catch (e: CancellationException) {
            throw e
        } catch (_: Exception) {
            return
        }
        if (newer.isEmpty()) return
        host.state.update { st ->
            val known2 = st.items.mapTo(HashSet()) { it.key }
            val rows = newer.map(::toChatItem).filter { it.key !in known2 }
            val live = st.items.indexOfLast { it is ChatItem.Msg && it.mine }   // the user's bubble of the reply that runs
            if (rows.isEmpty()) st
            else if (live < 0) st.copy(items = st.items + rows)
            else st.copy(items = st.items.subList(0, live) + rows + st.items.subList(live, st.items.size))
        }
    }

    /** After a reply: note the newest id, and keep the newest page for the next open (the rows on screen stay as they are). */
    fun remember() {
        host.scope.launch {
            runCatching {
                val api = host.api()
                val ms = api.get<List<StoredMessage>>("/api/messages?limit=${ChatViewModel.PAGE}")
                lastId = ms.lastOrNull()?.id ?: 0
                host.sessions.keep(api, Caches.MESSAGES, ms)
            }
        }
    }
}

/** What [ChatHistory.openAt] found: on screen, not there (or not answered), or a reply is written now (ask again once it ends). */
enum class OpenAt { Shown, Missing, Later }

/** A stored message as a row of the chat. */
internal fun toChatItem(m: StoredMessage) =
    ChatItem.Msg("m${m.id}", mine = m.role == "user", text = m.content, id = m.id, replies = m.replies, at = (m.createdAt * 1000).toLong(),
        reaction = m.reaction, briefing = m.briefing, comparison = m.comparison, trip = m.trip, images = m.images, files = m.attachments, autoText = m.autoText,
        fromCall = m.via == "call", callId = m.callId?.takeIf { it.isNotEmpty() })

/**
 * The rows after the newest page was loaded again while it was on screen (the news check). The shown rows are matched to the stored
 * messages ([mergeStoredRows]): rows that are not messages (browser and phone cards, chips, approvals) stay where they are, and a
 * message stored after the reply is appended. A shown message that the page no longer has, inside the page's id range, is dropped
 * (deleted on the server). Null when no shown message is on the page: then the page replaces the list.
 */
internal fun refreshNewest(shown: List<ChatItem>, stored: List<ChatItem>): List<ChatItem>? {
    val storedIds = stored.filterIsInstance<ChatItem.Msg>().mapNotNullTo(HashSet()) { it.id }
    if (shown.none { it is ChatItem.Msg && it.id != null && it.id in storedIds }) return null
    val merged = mergeStoredRows(shown, stored)
    val oldest = storedIds.minOrNull() ?: return merged
    return merged.filter { it !is ChatItem.Msg || it.id == null || it.id in storedIds || it.id < oldest }
}

/**
 * The shown rows after a reply, matched to the stored messages (the shown row's key stays, so the list updates the row in place).
 * (1) A shown message with an id takes the stored message with that id. (2) A shown message without an id (just streamed) takes,
 * from the newest end, the stored messages whose ids are not shown, while the role agrees (the first mismatch stops it). (3) Stored
 * messages newer than the newest matched one that matched nothing (e.g. one another device sent) are appended at the end, in
 * order, with their own keys. Rows that are not messages stay where they are.
 */
internal fun mergeStoredRows(shown: List<ChatItem>, stored: List<ChatItem>): List<ChatItem> {
    val shownMsgs = shown.filterIsInstance<ChatItem.Msg>()
    val storedMsgs = stored.filterIsInstance<ChatItem.Msg>()   // oldest first
    val indexById = HashMap<Long, Int>()
    storedMsgs.forEachIndexed { i, m -> m.id?.let { indexById.putIfAbsent(it, i) } }
    val swap = HashMap<String, ChatItem.Msg>()                   // shown key -> the stored message it takes
    val used = HashSet<Int>()                                    // stored indexes taken
    for (o in shownMsgs) {
        val i = (o.id ?: continue).let { indexById[it] } ?: continue
        swap[o.key] = storedMsgs[i].copy(key = o.key)
        used += i
    }
    val shownIds = shownMsgs.mapNotNullTo(HashSet()) { it.id }
    val candidates = storedMsgs.indices.filter { storedMsgs[it].id !in shownIds && it !in used }
    var c = candidates.size - 1
    val folded = HashSet<String>()                               // streamed bubbles that one stored reply covers
    for (run in idLessRuns(shown).asReversed()) {
        var matched = 0
        for (o in run.asReversed()) {
            if (c < 0) break
            val i = candidates[c]
            if (storedMsgs[i].mine != o.mine) break
            c--
            matched++
            swap[o.key] = storedMsgs[i].copy(key = o.key)
            used += i
        }
        // a reply split by chips or cards is one reply: its earlier streamed bubbles go, the stored text is in the last one
        if (matched > 0) run.dropLast(matched).forEach { folded += it.key }
    }
    val newest = used.maxOrNull() ?: -1
    val extra = storedMsgs.indices.filter { it !in used && it > newest }.map { storedMsgs[it] }
    return shown.mapNotNull { if (it.key in folded) null else if (it is ChatItem.Msg) swap[it.key] ?: it else it } + extra
}

/**
 * The id-less assistant (or user) bubbles of one reply, in order. Rows that are not messages (tool chips, login and approval cards,
 * browser cards, notices) sit between the parts of one live reply, so they never end a run (owner report 2026-11-19: a login card
 * between two parts left the first part on screen next to the stored whole). A message with an id (a stored one: another turn) ends
 * a run, and a bubble of the other author starts a new one.
 */
private fun idLessRuns(shown: List<ChatItem>): List<List<ChatItem.Msg>> {
    val runs = ArrayList<MutableList<ChatItem.Msg>>()
    var open = false   // the last message row is an id-less bubble
    for (row in shown) {
        if (row !is ChatItem.Msg) continue
        if (row.id == null) {
            val run = runs.lastOrNull()
            if (open && run != null && run.last().mine == row.mine) run += row else runs += mutableListOf(row)
            open = true
        } else {
            open = false
        }
    }
    return runs
}

