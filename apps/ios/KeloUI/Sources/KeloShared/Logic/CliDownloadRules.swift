import Foundation
import KeloCore

/// Claude / Antigravity download rules (mirror of shared Kotlin chat/CliDownloadRules.kt: the same names and the same answers).
public enum CliDownloadRules {
    /// The states this app draws; any other is shown with the server's `message` only (never an empty box).
    public static let known: Set<String> = ["absent", "downloading", "removing", "ready", "failed", "unavailable", "local"]
    /// The delete dialog's "also delete the sign-in" checkbox starts here every time it opens (owner Q2 = c: off).
    public static let loginDefault = false

    /// Only an absent or failed one that this device can manage offers the download confirm.
    public static func offered(_ d: CliDownload?) -> Bool { guard let d else { return false }; return d.canManage && (d.state == "absent" || d.state == "failed") }
    /// A job runs only while `downloading` / `removing`; any other state (an unknown one too) ends the follow.
    public static func finished(_ d: CliDownload) -> Bool { d.state != "downloading" && d.state != "removing" }
    /// Whole minutes since the server's start, rounded up, at least 1; nil (no line) when the start is missing, 0, negative or not
    /// finite. It subtracts the server's start from the device clock (the view has no server "now"; a far-off clock shows wrong minutes).
    public static func elapsedMinutes(startedAt: Double?, now: Double) -> Int? {
        guard let s = startedAt, s > 0, s.isFinite else { return nil }
        return max(1, Int((max(0, now - s) / 60).rounded(.up)))
    }
    /// A failed read that can succeed later (no connection, a timeout, busy, restarting): the follow goes on. 401 / 403 / 404 ...: it ends.
    public static func transientRead(_ status: Int) -> Bool { status == ApiError.noResponse || status == 408 || status == 429 || status >= 500 }
    @MainActor public static func stepKey(_ step: String?) -> StringKey {
        switch step {
        case "building": return R.string.cli_download_step_building
        case "starting": return R.string.cli_download_step_starting
        case "restarting": return R.string.cli_download_step_restarting
        default: return R.string.cli_download_step_preparing
        }
    }
    /// The box's Cancel: not while the server restarts (a DELETE then still works; the box just does not offer it).
    public static func cancelShown(_ d: CliDownload) -> Bool { d.step != "restarting" }
    public static func isMainModel(_ codeOrDetail: String?) -> Bool { codeOrDetail?.contains("main_model_uses_download") == true }
    public static func deleteQuery(withLogin: Bool) -> String { withLogin ? "?login=1" : "" }
    /// The reason in the box: a failed download, or a delete that did not finish (the server keeps `ready` then).
    public static func errorShown(_ d: CliDownload) -> String? {
        guard let e = d.error, !e.isEmpty, ["failed", "ready", "absent"].contains(d.state) else { return nil }; return e
    }
    /// What a finished delete left behind (the server's sentence), a muted line.
    public static func warningShown(_ d: CliDownload) -> String? {
        guard let w = d.warning, !w.isEmpty, ["ready", "absent"].contains(d.state) else { return nil }; return w
    }
    public static func lateCancelShown(_ d: CliDownload) -> Bool { d.state == "ready" && d.cancelLate }
    /// A picker moved to `after` (main, fallback or background): the confirm opens once per explicit pick when it can be downloaded.
    public static func askOnPick(before: String, after: String, _ p: ModelProvider?) -> Bool { after != before && offered(p?.download) }
    /// One box per CLI on the page: a picker's box only when its provider is not already boxed above it (main, then fallback).
    public static func pickedBoxShown(shownBefore: [String], picked: String) -> Bool { !shownBefore.contains(picked) }
    /// The size and time lines of the confirm: only the numbers this server measured (nil = none measured), as Kotlin CliDownloadRules.lines.
    public static func confirmLines(_ d: CliDownload) -> [ConfirmLine] {
        var lines: [ConfirmLine] = []
        if let s = d.size { lines.append(.size(s)) }
        if let t = d.took { lines.append(.time(t)) }
        return lines
    }
    /// Whole minutes of a measured time, rounded up, at least 1 (the confirm's time line).
    public static func confirmMinutes(_ seconds: Double) -> Int { max(1, Int((seconds / 60).rounded(.up))) }
    /// The server says why and cannot be reached (an unanswering sidecar): its hint is shown alone, not with the "not answering" line.
    public static func hintOnly(_ cli: CliStatus) -> Bool { !cli.installed && cli.remote && !cli.hint.isEmpty }
    /// The failed download's reason, or nil when the server gave none (the box then says the app's own line).
    public static func failedText(_ d: CliDownload) -> String? { errorShown(d) }
}

/// One line of the download confirm: the size or the time the server measured last time.
public enum ConfirmLine: Equatable, Sendable {
    case size(Int64)
    case time(Double)
}
