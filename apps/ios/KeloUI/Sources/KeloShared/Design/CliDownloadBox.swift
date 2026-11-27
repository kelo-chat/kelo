import SwiftUI
import KeloCore

/// The Claude / Antigravity download lines under a picker (mirror of Kotlin chat/CliDownload.kt CliDownloadBox). The caller puts it in
/// a KeyBox; for the main model the CLI's own lines come first. Each state is drawn only as CliDownloadRules says.
struct CliDownloadBox: View {
    let download: CliDownload
    let displayName: String
    let now: Double
    let error: String
    let onDownload: () -> Void
    let onCancel: () -> Void
    let onDelete: () -> Void
    @Environment(\.kelo) private var c

    var body: some View {
        let d = download
        VStack(alignment: .leading, spacing: 8) {
            if d.state == "unavailable" || (!d.canManage && d.state != "ready" && d.state != "local") {
                if !d.message.isEmpty { MutedText(d.message, small: true) }
            } else {
                switch d.state {
                case "absent":
                    if let e = CliDownloadRules.errorShown(d) { ErrorText(e, small: true) }
                    if let w = CliDownloadRules.warningShown(d) { MutedText(w, small: true) }
                    SecondaryButton(L(R.string.cli_download_button), action: onDownload)
                case "removing":
                    HStack(spacing: 8) { ProgressView(); MutedText(L(R.string.cli_download_removing), small: true) }
                case "downloading":
                    HStack(spacing: 8) { ProgressView(); MutedText(stepLine(d), small: true) }
                    if CliDownloadRules.cancelShown(d) { SecondaryButton(L(R.string.cli_download_cancel), action: onCancel) }
                case "failed":
                    ErrorText(CliDownloadRules.failedText(d) ?? L(R.string.cli_download_failed), small: true)
                    SecondaryButton(L(R.string.cli_download_retry), action: onDownload)
                case "ready":
                    if let e = CliDownloadRules.errorShown(d) { ErrorText(e, small: true) }      // a delete that did not finish
                    if let w = CliDownloadRules.warningShown(d) { MutedText(w, small: true) }
                    if CliDownloadRules.lateCancelShown(d) { MutedText(L(R.string.cli_download_cancel_late), small: true) }
                    if d.canManage { SecondaryButton(L(R.string.cli_download_delete), action: onDelete) }
                    else if !d.message.isEmpty { MutedText(d.message, small: true) }
                case "local":
                    EmptyView()
                default:
                    if !d.message.isEmpty { MutedText(d.message, small: true) }
                }
            }
            if !error.isEmpty { ErrorText(error, small: true) }
        }
    }

    /// "Downloading… · 2 min so far"; the minutes line only when the server gave a start.
    @MainActor private func stepLine(_ d: CliDownload) -> String {
        var line = L(CliDownloadRules.stepKey(d.step))
        if let n = CliDownloadRules.elapsedMinutes(startedAt: d.startedAt, now: now) {
            line += " · " + L(R.string.cli_download_elapsed, P(R.plurals.cli_download_minutes, n, n))
        }
        return line
    }
}

/// The delete dialog: the download goes; the sign-in goes only when its checkbox is ticked (it starts off every time the dialog opens).
struct CliDeleteSheet: View {
    let name: String
    let onDelete: (Bool) -> Void
    let onCancel: () -> Void
    @Environment(\.kelo) private var c
    @State private var withLogin = CliDownloadRules.loginDefault

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 12) {
                SheetHeader(L(R.string.cli_download_delete_confirm, name)) { onCancel() }
                Toggle(isOn: $withLogin) {
                    Text(L(R.string.cli_download_delete_login)).font(KeloFont.body).foregroundStyle(c.ink).fixedSize(horizontal: false, vertical: true)
                }
                .toggleStyle(CheckboxStyle())
                MutedText(withLogin ? L(R.string.cli_download_delete_login_gone) : L(R.string.cli_download_delete_login_kept), small: true)
                PrimaryButton(L(R.string.delete)) { onDelete(withLogin) }
                SecondaryButton(L(R.string.cancel), fill: true) { onCancel() }
            }
            .padding(.horizontal, 20).padding(.bottom, 24)
        }
        .onAppear { withLogin = CliDownloadRules.loginDefault }
    }
}
