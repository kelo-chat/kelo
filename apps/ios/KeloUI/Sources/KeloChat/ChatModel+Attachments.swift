import Foundation
import KeloCore
import KeloShared

// The attachment tray: picking, uploading in the background and taking a chip off again.

/// Limits execution of prepare() to one attachment at a time so photo decoding/resizing does not spike memory.
actor PrepareLock {
    private var locked = false
    private var waiters: [CheckedContinuation<Void, Never>] = []

    func withLock<T>(_ work: () async throws -> T) async throws -> T {
        await lock()
        defer { unlock() }
        return try await work()
    }

    private func lock() async {
        if !locked {
            locked = true
            return
        }
        await withCheckedContinuation { waiters.append($0) }
    }

    private func unlock() {
        if !waiters.isEmpty {
            let next = waiters.removeFirst()
            next.resume()
        } else {
            locked = false
        }
    }
}

extension ChatModel {
    /// Puts a chip in the tray at once and uploads in the background. `prepare` reads the pick (and makes a photo smaller) off the
    /// main thread; the uploader refuses a file over what this route takes before a byte is sent.
    public func attach(image: Bool, label: String,
                       prepare: @escaping @Sendable () async throws -> PreparedUpload) {
        guard let api = api() else { return }
        seq += 1
        let id = "a\(seq)"
        attachments.append(Attachment(id: id, name: label, image: image))
        let uploader = self.uploader
        let prepareLock = self.prepareLock
        uploads[id] = Task { [weak self] in
            var prepared: PreparedUpload?
            do {
                let p = try await prepareLock.withLock {
                    try await prepare()
                }
                prepared = p
                self?.change(id) { $0.name = p.name; $0.total = max(p.length, 0); $0.thumbnail = p.thumbnail }
                let path = try await uploader.upload(api: api, name: p.name, source: p.source, type: p.type) { sent, total in
                    Task { @MainActor in self?.change(id) { $0.sent = sent; $0.total = total } }
                }
                let stored = UploadRules.stored(path, fallback: p.name)
                Task { @MainActor in
                    self?.change(id) { $0.state = .done; $0.stored = stored; $0.sent = $0.total }
                }
                _ = await api.uploadLimits.get()
            } catch is CancellationError {
            } catch let e as UploadTooLarge {
                self?.fail(id, .tooLarge(e.limit))
            } catch let e as ApiError {
                self?.fail(id, UploadRules.error(e))
            } catch {
                self?.fail(id, .unreadable)
            }
            self?.uploads[id] = nil
            prepared?.cleanup()
        }
    }

    /// Puts every picture into the tray (no count limit); each picture is scaled (long edge at most 2048) and uploaded like a single photo pick.
    public func attachPictures(_ pictures: [Data], label: String) {
        for data in pictures {
            attach(image: true, label: label) { try PhotoPrep.prepare(data, display: nil) }
        }
    }

    private func change(_ id: String, _ f: (inout Attachment) -> Void) {
        guard let i = attachments.firstIndex(where: { $0.id == id }) else { return }
        f(&attachments[i])
    }

    private func fail(_ id: String, _ e: AttachError) {
        change(id) { $0.state = .failed; $0.error = e }
        onEvent(.error)
    }

    /// The chip's ×: a running upload is cancelled; one already up is taken off the server again.
    public func removeAttachment(_ id: String) {
        guard let a = attachments.first(where: { $0.id == id }) else { return }
        uploads.removeValue(forKey: id)?.cancel()
        attachments.removeAll { $0.id == id }
        if a.state == .done, let stored = a.stored, let api = api() {
            Task { _ = try? await api.request("DELETE", "/api/uploads/\(KeloApi.segment(stored))") }
        }
    }
}
