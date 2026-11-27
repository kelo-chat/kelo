import Foundation
import KeloCore

/// What the download confirm knows about running work (mirror of Kotlin chat/CliRestart.kt WorkLook): nothing to ask (no restart),
/// the list, or that it could not be read.
public enum WorkLook: Equatable, Sendable {
    case notAsked
    case loaded([WorkItem])
    case unknown
}

/// The first download's restart notice (mirror of Kotlin chat/CliRestart.kt CliRestartRules): the same names and the same answers.
public enum CliRestartRules {
    /// The confirm reads the work list only when the server says this download restarts it.
    public static func asksWork(_ d: CliDownload?) -> Bool { d?.restart == true }

    /// The window is the server's own measure of the last download here (`took`), whole seconds; none: 0 (only running work).
    public static func window(_ d: CliDownload) -> Int {
        guard let t = d.took, t.isFinite, t > 0 else { return 0 }
        return Int(min(t, Double(Int32.max)))
    }

    public static func workPath(_ d: CliDownload) -> String { "/api/server-update/work?within=\(window(d))" }

    /// The kind's word, or nil for an unknown kind (its name and state only).
    @MainActor public static func kindKey(_ kind: String) -> StringKey? {
        switch kind {
        case "chat": return R.string.cli_download_work_chat
        case "schedule": return R.string.cli_download_work_schedule
        case "background": return R.string.cli_download_work_background
        case "job": return R.string.cli_download_work_job
        case "approval": return R.string.cli_download_work_approval
        case "payment": return R.string.cli_download_work_payment
        default: return nil
        }
    }

    /// The state's words (with the time as its argument), or nil for an unknown state (no state part).
    @MainActor public static func stateKey(_ state: String) -> StringKey? {
        switch state {
        case "running": return R.string.cli_download_work_running
        case "waiting_owner": return R.string.cli_download_work_waiting
        case "starts": return R.string.cli_download_work_starts
        default: return nil
        }
    }

    /// "<kind> · <name> (<of>) · <state>": empty parts are left out. `kind` and `state` are the already localized words (nil when
    /// unknown); `of` (the run that asked) is shown only for an approval.
    public static func line(kind: String?, item: WorkItem, state: String?) -> String {
        let name = item.name.isEmpty ? nil : (item.kind == "approval" && !item.of.isEmpty ? "\(item.name) (\(item.of))" : item.name)
        return [kind, name, state].compactMap { $0 }.joined(separator: " · ")
    }

    /// "Download anyway" when work would be cut or the list could not be read; else "Download".
    public static func anyway(_ look: WorkLook) -> Bool {
        switch look {
        case .unknown: return true
        case .loaded(let items): return !items.isEmpty
        case .notAsked: return false
        }
    }
}
