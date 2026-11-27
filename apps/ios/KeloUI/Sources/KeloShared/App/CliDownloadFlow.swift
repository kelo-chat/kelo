import Foundation
import KeloCore

/// Download, cancel, delete and follow Claude / Antigravity (mirror of shared Kotlin chat/CliDownloadFlow.kt). The follow reads
/// GET .../download every `pollSeconds` (CliUpdateRules.pollSeconds, the brief's 2 s) while the job runs; a read that can succeed later
/// keeps it going with the reason shown; one that cannot (401/403/404...) ends it with the reason; `now` is the clock at each good read,
/// so the elapsed line moves with the poll (no timer of its own). Every action clears the old line first.
///
/// Lifetime (review fix 1): the page calls `stop()` when it goes away: its follows and its own actions end there (the server's job
/// goes on, and the next open follows it again). One follow runs per CLI at a time: asking again joins the running one.
@MainActor @Observable final class CliDownloadFlow {
    private(set) var now: Double
    private(set) var problem: (name: String, text: String)?
    @ObservationIgnored private let api: KeloApi
    @ObservationIgnored private let onView: @MainActor (String, CliDownload) -> Void
    @ObservationIgnored private let onEnded: @MainActor () async -> Void
    @ObservationIgnored private let pollSeconds: Double
    @ObservationIgnored private let clock: () -> Double
    @ObservationIgnored private var followers: [String: (id: UUID, task: Task<Void, Never>)] = [:]
    @ObservationIgnored let jobs = Jobs()
    /// The download confirm's running-work look for `name` (nil until asked; the dialog waits while it is still being read).
    private(set) var work: (name: String, look: WorkLook)?
    @ObservationIgnored private var askJob: Task<Void, Never>?

    init(api: KeloApi, onView: @escaping @MainActor (String, CliDownload) -> Void, onEnded: @escaping @MainActor () async -> Void,
         pollSeconds: Double = CliUpdateRules.pollSeconds, clock: @escaping () -> Double = { Date().timeIntervalSince1970 }) {
        self.api = api; self.onView = onView; self.onEnded = onEnded; self.pollSeconds = pollSeconds; self.clock = clock; now = clock()
    }

    /// The line of `problem` for this provider's box ("" for every other box).
    func text(for name: String) -> String { problem?.name == name ? problem?.text ?? "" : "" }
    private func path(_ name: String) -> String { "/api/providers/\(KeloApi.segment(name))/download" }

    /// How many follows run now (one per CLI at most).
    var followerCount: Int { followers.count }

    /// The page opened (or opened again) while jobs run: follow each of them.
    func followRunning(_ providers: [ModelProvider]) {
        for p in providers where p.download.map({ !CliDownloadRules.finished($0) }) == true {
            jobs.run { [self] in await follow(p.name); await onEnded() }
        }
    }

    /// Follows `name`'s job until it ends (or the page stops). A follow that runs already is joined, not doubled.
    func follow(_ name: String) async {
        if followers[name] == nil {
            let id = UUID()
            let task = Task { @MainActor [self] in
                await poll(name)
                if followers[name]?.id == id { followers[name] = nil }
            }
            followers[name] = (id, task)
        }
        await followers[name]?.task.value
    }

    /// The confirm for `name` opens. When the server says this download restarts it, the running work is read first (the window is
    /// the measured time of the last download); otherwise nothing is asked. A new ask replaces the old look.
    func askFor(_ name: String, _ d: CliDownload?) {
        askJob?.cancel()
        work = nil
        guard let d, CliRestartRules.asksWork(d) else { work = (name, .notAsked); return }
        askJob = Task { @MainActor [self] in
            let look: WorkLook
            do {
                look = .loaded(try await api.get(CliRestartRules.workPath(d), as: WorkList.self).items)
            } catch {
                look = .unknown
            }
            guard !Task.isCancelled else { return }
            work = (name, look)
        }
    }

    /// The page is gone: the follows and the actions it started end now (no further reads from this page).
    func stop() {
        askJob?.cancel()
        jobs.cancelAll()
        for f in followers.values { f.task.cancel() }
        followers = [:]
    }

    private func poll(_ name: String) async {
        while !Task.isCancelled {
            do {
                let d: CliDownload = try await api.get(path(name), as: CliDownload.self)
                guard !Task.isCancelled else { return }
                if problem?.name == name { problem = nil }
                now = clock()
                onView(name, d)
                if CliDownloadRules.finished(d) { return }
            } catch let e as ApiError {
                guard !Task.isCancelled else { return }
                problem = (name, e.detail)
                if !CliDownloadRules.transientRead(e.status) { return }   // waiting cannot change it: say why, stop
            } catch { return }
            try? await Task.sleep(nanoseconds: UInt64(pollSeconds * 1_000_000_000))
        }
    }

    /// The confirm's Yes. A 428 goes to `onConsent` with the provider's name: the page asks, then calls start again.
    func start(_ name: String, onConsent: @escaping @MainActor (String) -> Void) {
        problem = nil
        jobs.run { [self] in
            do {
                onView(name, try await api.post(path(name), body: .object([:]), as: CliDownload.self))
                await follow(name)
            } catch let e as ApiError {
                if let n = ProviderConsentRules.requiredBy(e) { onConsent(n) } else { problem = (name, e.detail) }
            } catch {}
            await onEnded()
        }
    }

    /// Cancel during a download: the same DELETE without ?login; the server makes it the updater's cancel (202 + the view).
    func cancel(_ name: String) {
        problem = nil
        jobs.run { [self] in
            do {
                let r = try await api.delete(path(name), as: CliDeleteResult.self)
                if let d = r.download { onView(name, d) }
                await follow(name)
            } catch let e as ApiError { problem = (name, e.detail) } catch {}
            await onEnded()
        }
    }

    /// Delete; `mainModel` is the app's sentence for the main-model refusal; `onResult` gets the answer before the follow.
    func delete(_ name: String, withLogin: Bool, mainModel: String, onResult: @escaping @MainActor (CliDeleteResult) async -> Void) {
        problem = nil
        jobs.run { [self] in
            do {
                let r = try await api.delete(path(name) + CliDownloadRules.deleteQuery(withLogin: withLogin), as: CliDeleteResult.self)
                if let d = r.download { onView(name, d) }
                await onResult(r)
                await follow(name)
            } catch let e as ApiError {
                problem = (name, CliDownloadRules.isMainModel(e.code) || CliDownloadRules.isMainModel(e.detail) ? mainModel : e.detail)
            } catch {}
            await onEnded()
        }
    }
}
