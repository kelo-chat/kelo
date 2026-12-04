import Foundation
import KeloCore
import KeloShared

// Loading the history: the first page, older pages, news from another phone, the briefing cards, and finding a message's row.

extension ChatModel {
    // ---- history -----------------------------------------------------------------------------------------------------------

    public func reload() {
        Task { [weak self] in await self?.refreshing { try await self?.reloadNow() } }
    }

    private func fetch(_ path: String) async throws -> [ChatMessage] {
        guard let api = api() else { throw ApiError(status: 401, detail: "signed out") }
        return ChatMessage.parseList(try await api.request("GET", path))
    }

    /// `afterReply`: a reply just ended and its rows are on screen; each message is swapped for its stored version in place
    /// (`ChatReducer.mergeStored`), so the tidier stored text, the answer buttons and cards come in and nothing else moves.
    /// `keepRows`: the news check while the newest page is on screen; the rows that are not messages stay (`ChatReducer.refreshNewest`).
    func reloadNow(afterReply: Bool = false, keepRows: Bool = false) async throws {
        let ms = try await fetch("/api/messages?limit=\(Self.page)")
        app.cache.put("messages", ChatHistory.trim(ms))
        if busy { return }   // a reply started meanwhile: its own items are on screen
        _ = await syncViews()
        if busy { return }   // a send or a reply started while the views were asked for: its bubble has no stored id yet, so this page must not replace the list
        lastId = ms.last?.id ?? 0
        let fresh = ms.map(ChatReducer.item)
        let kept = keepRows ? ChatReducer.refreshNewest(items, fresh) : nil
        // the red rows of sends not delivered yet stay on screen through a reload (matched by their client id only, below)
        let held = items.filter { rowSendId($0) != nil }
        items = withViews(kept ?? (afterReply ? ChatReducer.mergeStored(items, fresh) : fresh))
        for row in held where !items.contains(where: { $0.key == row.key }) { items.append(row) }
        dropDelivered(ms)   // a red row whose send the page shows as delivered (its client id) goes
        hasNewer = false   // the newest page is in: a search window (if one was on screen) is gone
        secrets = SecretRules.settled(secrets)
        refreshAsks(force: true)   // a location card still waiting (it is not a stored message) comes back at the end
        loaded = true
        if !afterReply && kept == nil { hasOlder = ms.count >= Self.page }
        offline = false
        await loadFollowupsNow()
        await refreshSecretsNow()
    }

    /// A server that cannot be reached leaves what is shown and only marks it as possibly old.
    func refreshing(_ block: () async throws -> Void) async {
        do {
            try await block()
            if offline { offline = false }
        } catch is CancellationError {
        } catch let e as ApiError {
            if !e.isUnauthorized { offline = true }
        } catch {
            offline = true
        }
    }

    /// Older messages when the list is scrolled to its top (before_id).
    public func loadOlder() {
        guard hasOlder, !loadingOlder, let first = items.lazy.compactMap({ $0.asMsg?.id }).first else { return }
        loadingOlder = true
        Task { [weak self] in
            guard let self else { return }
            defer { self.loadingOlder = false }
            guard let ms = try? await self.fetch("/api/messages?limit=\(Self.page)&before_id=\(first)") else { return }
            let known = Set(self.items.map(\.key))
            self.items = ms.map(ChatReducer.item).filter { !known.contains($0.key) } + self.items
            self.hasOlder = ms.count >= Self.page
        }
    }

    /// The chat history was cleared on the server (마이 → 대화 기록 삭제): the rows on screen go, then the (empty) history is asked again.
    public func forgetHistory() {
        app.cache.put("pendingSends", [LostSend]())   // the sends kept for a check go with the history
        pendingRetries = []
        lastId = 0
        items = []
        hasOlder = false
        hasNewer = false
        followups = [:]
        asks = []
        secrets = []
        reload()
    }

    /// Another phone may have talked to the same assistant: while idle and in view, reload when the newest message changed.
    /// The server's views (GET /api/chat/views): fetched when they changed since `viewsVersion`; true when they changed. An older server
    /// (no such route) leaves the cards as they are.
    func syncViews() async -> Bool {
        guard let api = api() else { return false }
        do {
            let a = ChatViewsAnswer.parse(try await api.request("GET", "/api/chat/views?since=\(viewsVersion)"))
            viewsAt = a.at
            if a.unchanged { return false }
            views = a.items
            viewsVersion = a.version
            return true
        } catch {
            return false
        }
    }

    /// The rows with the server's views applied (`ChatReducer.applyViews`); the rows as they are while nothing was fetched.
    func withViews(_ rows: [ChatItem], insert: Bool = true) -> [ChatItem] {
        guard let views else { return rows }
        return ChatReducer.applyViews(rows, views, checkedAt: viewsAt, insert: insert)
    }

    public func checkForNews() async {
        if hasNewer { return }   // a search window stays as it is; the end of it loads what is newer
        if busy { await newsWhileBusy(); return }
        await refreshing {
            let changed = await syncViews()
            let ms = try await fetch("/api/messages?limit=1")
            if (ms.last?.id ?? 0) != lastId && !busy {
                app.activity.touch()   // a new message came in: the character wakes up
                try await reloadNow(keepRows: true)   // the cards of the replies on screen stay
            } else if changed && !busy {
                items = withViews(items)   // a tab or the phone was shown or closed on the server
            }
        }
    }

    /// While a reply is written the news check still runs: a stored message that is not part of this reply (a notification's task, another
    /// phone's) goes in before the live rows. The end of the reply loads the list as before.
    private func newsWhileBusy() async {
        guard let ms = try? await fetch("/api/messages?limit=\(Self.page)") else { return }
        let shownNewest = items.compactMap { $0.asMsg?.id }.max() ?? lastId
        let fresh = ms.filter { $0.id > shownNewest && $0.role != "user" }.map(ChatReducer.item)
        guard !fresh.isEmpty else { return }
        let at = items.lastIndex(where: { $0.asMsg?.id != nil }).map { $0 + 1 } ?? 0   // before the live rows, which carry no stored id yet
        items.insert(contentsOf: fresh, at: at)
    }

    /// After a reply: note the newest id, and keep the newest page for the next open.
    func remember() {
        Task { [weak self] in
            guard let self, let ms = try? await self.fetch("/api/messages?limit=\(Self.page)") else { return }
            self.lastId = ms.last?.id ?? 0
            self.app.cache.put("messages", ChatHistory.trim(ms))
        }
    }

    /// The briefing cards on screen, asked for again when GET /api/agent/status "briefing_rev" changes (its hours line answered on
    /// another device, or here): the card follows without a reload (Android ChatViewModel.refreshBriefings).
    public func refreshBriefings() {
        guard items.contains(where: { $0.asMsg?.briefing != nil }) else { return }
        Task { [weak self] in
            guard let self, let ms = try? await self.fetch("/api/messages?limit=\(Self.page)") else { return }
            var fresh: [Int64: BriefingCard] = [:]
            for m in ms { if let b = m.briefing { fresh[m.id] = b } }
            self.items = ChatReducer.withBriefings(self.items, fresh)
        }
    }

    // ---- scrolling to a message --------------------------------------------------------------------------------------------

    /// The row key of the stored message `id`, if it is in the list.
    public func rowKey(forMessage id: Int64) -> String? {
        rows.first { $0.asMsg?.id == id || $0.asCall?.lines.contains { $0.id == id } == true }?.key
    }

    /// The call whose card holds the stored message `id`, if it is in the list.
    public func callId(forMessage id: Int64) -> String? { CallCards.cardWith(rows, id: id)?.callId }
}
