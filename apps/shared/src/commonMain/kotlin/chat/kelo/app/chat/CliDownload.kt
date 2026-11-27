package chat.kelo.app.chat

import androidx.compose.foundation.layout.*
import androidx.compose.foundation.selection.toggleable
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Checkbox
import androidx.compose.material3.CheckboxDefaults
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import chat.kelo.app.my.CliDownload
import chat.kelo.app.my.CliStatus
import chat.kelo.app.my.CliUpdateRules
import chat.kelo.app.my.ProviderDetail
import chat.kelo.app.my.dayTime
import chat.kelo.app.my.storageSize
import chat.kelo.app.res.*
import chat.kelo.app.ui.components.ErrorText
import chat.kelo.app.ui.components.KeyBox
import chat.kelo.app.ui.components.MutedText
import chat.kelo.app.ui.components.SecondaryButton
import chat.kelo.app.ui.text.plural
import chat.kelo.app.ui.text.string
import chat.kelo.app.ui.theme.Kelo
import kotlin.math.ceil
import kotlin.math.max

/**
 * Confirmation dialog before downloading Claude Code or Antigravity CLI to the Kelo server.
 * Displays title, body, and measured size/time lines only when available.
 */
@Composable
fun CliDownloadDialog(
    displayName: String,
    download: CliDownload?,
    onYes: () -> Unit,
    onDismiss: () -> Unit,
    /** the running work of a restart (CliDownloadFlow.work): asked before the confirm opens */
    work: WorkLook = WorkLook.NotAsked,
    /** the work's local time, from the server's epoch seconds */
    time: @Composable (Double) -> String = { dayTime((it * 1000).toLong()) },
) {
    val c = Kelo.colors
    val lines = download?.let { CliDownloadRules.lines(it) }.orEmpty()
    AlertDialog(
        onDismissRequest = onDismiss,
        containerColor = c.card,
        title = { Text(string(Res.string.cli_download_title, displayName), color = c.ink) },
        text = {
            Column(verticalArrangement = Arrangement.spacedBy(6.dp)) {
                Text(string(Res.string.cli_download_body, displayName), color = c.ink)
                lines.forEach { line ->
                    when (line.kind) {
                        CliDownloadRules.LineKind.Size -> {
                            line.bytes?.let { b ->
                                Text(
                                    string(Res.string.cli_download_last_size, storageSize(b)),
                                    color = c.muted,
                                    fontSize = 13.sp,
                                )
                            }
                        }
                        CliDownloadRules.LineKind.Time -> {
                            line.seconds?.let { s ->
                                val mins = max(1, ceil(s / 60.0).toInt())
                                val timeStr = plural(Res.plurals.cli_download_minutes, mins, mins)
                                Text(
                                    string(Res.string.cli_download_last_time, timeStr),
                                    color = c.muted,
                                    fontSize = 13.sp,
                                )
                            }
                        }
                    }
                }
                if (work !is WorkLook.NotAsked) {
                    Text(string(Res.string.cli_download_restart_note), color = c.ink)
                }
                when (work) {
                    is WorkLook.Unknown -> Text(string(Res.string.cli_download_work_unknown), color = c.ink)
                    is WorkLook.Loaded -> if (work.items.isNotEmpty()) {
                        Text(string(Res.string.cli_download_work_title), color = c.ink)
                        work.items.forEach { item ->
                            val kind = CliRestartRules.kindWord(item.kind)?.let { string(it) }
                            val state = CliRestartRules.stateWord(item.state)?.let { string(it, time(item.at ?: 0.0)) }
                            Text(CliRestartRules.line(kind, item, state), color = c.muted, fontSize = 13.sp)
                        }
                        Text(string(Res.string.cli_download_work_after), color = c.muted, fontSize = 13.sp)
                    }
                    else -> {}
                }
            }
        },
        confirmButton = {
            TextButton(onClick = { onDismiss(); onYes() }) {
                Text(
                    string(if (CliRestartRules.anyway(work)) Res.string.cli_download_yes_anyway else Res.string.cli_download_yes),
                    color = c.accent,
                )
            }
        },
        dismissButton = {
            TextButton(onClick = onDismiss) {
                Text(string(Res.string.cancel), color = c.ink)
            }
        },
    )
}

@Composable
fun CliDownloadDialog(
    p: ProviderDetail,
    onYes: () -> Unit,
    onDismiss: () -> Unit,
    work: WorkLook = WorkLook.NotAsked,
) {
    CliDownloadDialog(
        displayName = p.displayName,
        download = p.download,
        onYes = onYes,
        onDismiss = onDismiss,
        work = work,
    )
}

@Composable
fun CliDownloadDialog(
    p: ProviderInfo,
    onYes: () -> Unit,
    onDismiss: () -> Unit,
    work: WorkLook = WorkLook.NotAsked,
) {
    CliDownloadDialog(
        displayName = p.displayName,
        download = p.download,
        onYes = onYes,
        onDismiss = onDismiss,
        work = work,
    )
}

/**
 * Confirmation dialog before deleting a downloaded CLI from the server.
 * Includes a checkbox to also delete the sign-in data (off by default).
 */
@Composable
fun CliDownloadDeleteDialog(
    displayName: String,
    onDelete: (withLogin: Boolean) -> Unit,
    onDismiss: () -> Unit,
) {
    val c = Kelo.colors
    var checked by remember { mutableStateOf(CliDownloadRules.LOGIN_DEFAULT) }

    AlertDialog(
        onDismissRequest = onDismiss,
        containerColor = c.card,
        title = { Text(string(Res.string.cli_download_delete), color = c.ink) },
        text = {
            Column(verticalArrangement = Arrangement.spacedBy(10.dp)) {
                Text(string(Res.string.cli_download_delete_confirm, displayName), color = c.ink, style = MaterialTheme.typography.bodyMedium)
                Row(
                    Modifier.fillMaxWidth().toggleable(value = checked, role = Role.Checkbox, onValueChange = { checked = it }).padding(vertical = 4.dp),
                    verticalAlignment = Alignment.CenterVertically,
                ) {
                    Checkbox(
                        checked = checked,
                        onCheckedChange = null,
                        colors = CheckboxDefaults.colors(checkedColor = c.accent, checkmarkColor = c.onAccent, uncheckedColor = c.muted),
                    )
                    Text(
                        string(Res.string.cli_download_delete_login),
                        color = c.ink,
                        style = MaterialTheme.typography.bodyMedium,
                        modifier = Modifier.padding(start = 8.dp),
                    )
                }
                Text(
                    string(if (checked) Res.string.cli_download_delete_login_gone else Res.string.cli_download_delete_login_kept),
                    color = c.muted,
                    style = MaterialTheme.typography.bodySmall,
                )
            }
        },
        confirmButton = {
            TextButton(onClick = { onDismiss(); onDelete(checked) }) {
                Text(string(Res.string.delete), color = c.danger)
            }
        },
        dismissButton = {
            TextButton(onClick = onDismiss) {
                Text(string(Res.string.cancel), color = c.ink)
            }
        },
    )
}

/**
 * The CLI status/download box for subscription models.
 * Handles absent, downloading (with step and elapsed time), failed, ready (with delete), unavailable, and local.
 */
@Composable
fun CliDownloadBox(
    download: CliDownload,
    displayName: String,
    cli: CliStatus? = null,
    /** the clock of the newest poll (CliDownloadFlow.now): the elapsed line moves with each poll */
    now: Double = System.currentTimeMillis() / 1000.0,
    /** the flow's last refusal or failed read, in the server's words (CliDownloadFlow.error) */
    error: String = "",
    onDownload: () -> Unit = {},
    onCancel: () -> Unit = {},
    onDelete: (withLogin: Boolean) -> Unit = {},
    installing: Boolean = false,
    installMsg: String = "",
    onInstall: () -> Unit = {},
    signInHere: Boolean = false,
    updating: Boolean = false,
    updateOutcome: CliUpdateRules.Outcome? = null,
    onUpdate: () -> Unit = {},
) {
    var confirmDelete by remember { mutableStateOf(false) }

    KeyBox {
        when {
            // unavailable, or a copy this server cannot manage: only the server's message; ready and local keep their box below
            download.state == "unavailable" || (!download.canManage && download.state !in setOf("ready", "local")) -> {
                if (download.message.isNotEmpty()) {
                    MutedText(download.message, small = true)
                }
            }
            download.state == "absent" -> {
                CliDownloadRules.errorShown(download)?.let { ErrorText(it, small = true) }
                CliDownloadRules.warningShown(download)?.let { MutedText(it, small = true) }
                SecondaryButton(string(Res.string.cli_download_button), onClick = onDownload)
            }
            download.state == "removing" -> {   // the server's delete job: followed until it ends (no button meanwhile)
                Row(
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.spacedBy(8.dp),
                ) {
                    CircularProgressIndicator(
                        modifier = Modifier.size(16.dp),
                        strokeWidth = 2.dp,
                        color = Kelo.colors.accent,
                    )
                    MutedText(string(Res.string.cli_download_removing), small = true)
                }
            }
            download.state == "downloading" -> {
                val step = string(CliDownloadRules.stepResource(download.step))
                // no start from the server: the step alone, never a number of minutes measured from nothing
                val mins = CliDownloadRules.elapsedMinutes(download.startedAt, now)
                val elapsed = mins?.let { string(Res.string.cli_download_elapsed, plural(Res.plurals.cli_download_minutes, it, it)) }
                Row(
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.spacedBy(8.dp),
                ) {
                    CircularProgressIndicator(
                        modifier = Modifier.size(16.dp),
                        strokeWidth = 2.dp,
                        color = Kelo.colors.accent,
                    )
                    MutedText(if (elapsed != null) "$step · $elapsed" else step, small = true)
                }
                if (CliDownloadRules.cancelShown(download)) SecondaryButton(string(Res.string.cli_download_cancel), onClick = onCancel)
            }
            download.state == "failed" -> {
                val err = CliDownloadRules.failedText(download) ?: string(Res.string.cli_download_failed)
                ErrorText(err, small = true)
                SecondaryButton(string(Res.string.cli_download_retry), onClick = onDownload)
            }
            download.state == "ready" -> {
                if (cli != null) {
                    // a sidecar that does not answer: the server's one sentence alone (its hint says why)
                    val hintOnly = !installing && CliDownloadRules.hintOnly(cli)
                    MutedText(
                        when {
                            hintOnly -> cli.hint
                            installing -> string(Res.string.model_cli_installing)
                            !cli.installed -> string(if (cli.remote) Res.string.model_cli_unreachable else Res.string.model_cli_not_installed)
                            cli.loggedIn == false -> string(Res.string.model_cli_login_needed)
                            cli.loggedIn == true -> string(if (cli.remote) Res.string.model_cli_ok_remote else Res.string.model_cli_ok_local)
                            else -> string(Res.string.model_cli_ok_unknown)
                        },
                        small = true,
                    )
                    val signInBelow = signInHere && cli.installed && cli.loggedIn != true
                    if (!hintOnly && (!cli.installed || cli.loggedIn != true) && !installing && cli.hint.isNotEmpty() && !signInBelow) {
                        MutedText(cli.hint, small = true)
                    }
                    if (cli.installed && (!cli.version.isNullOrEmpty() || !cli.updateHint.isNullOrEmpty())) {
                        val parts = listOfNotNull(
                            cli.version?.takeIf { it.isNotEmpty() }?.let { string(Res.string.model_cli_version, it) },
                            cli.latestVersion?.takeIf { cli.updateAvailable && it.isNotEmpty() }?.let { string(Res.string.model_cli_update_available, it) },
                            cli.updateHint?.takeIf { it.isNotEmpty() && !cli.updatable },
                        )
                        MutedText(parts.joinToString(string(Res.string.usage_group_joiner)), small = true)
                    }
                    if (updating) {
                        MutedText(string(Res.string.model_cli_updating), small = true)
                    } else if (CliUpdateRules.showButton(cli, busy = installing)) {
                        SecondaryButton(string(Res.string.model_cli_update_button), onClick = onUpdate)
                    }
                    when (updateOutcome) {
                        is CliUpdateRules.Outcome.Updated -> MutedText(string(Res.string.model_cli_update_done, updateOutcome.product, updateOutcome.version), small = true)
                        is CliUpdateRules.Outcome.Unchanged -> MutedText(string(Res.string.model_cli_update_unchanged, updateOutcome.product), small = true)
                        is CliUpdateRules.Outcome.Failed -> ErrorText(string(Res.string.model_cli_update_failed, updateOutcome.error), small = true)
                        else -> {}
                    }
                    if (installMsg.isNotEmpty()) MutedText(installMsg, small = true)
                }
                CliDownloadRules.errorShown(download)?.let { ErrorText(it, small = true) }       // a delete that did not finish
                CliDownloadRules.warningShown(download)?.let { MutedText(it, small = true) }
                if (CliDownloadRules.lateCancelShown(download)) MutedText(string(Res.string.cli_download_cancel_late), small = true)
                if (download.canManage) {
                    SecondaryButton(string(Res.string.cli_download_delete), onClick = { confirmDelete = true })
                } else if (download.message.isNotEmpty()) {
                    MutedText(download.message, small = true)
                }
            }
            download.state == "local" -> {
                if (cli != null) {
                    MutedText(
                        when {
                            installing -> string(Res.string.model_cli_installing)
                            !cli.installed -> string(if (cli.remote) Res.string.model_cli_unreachable else Res.string.model_cli_not_installed)
                            cli.loggedIn == false -> string(Res.string.model_cli_login_needed)
                            cli.loggedIn == true -> string(if (cli.remote) Res.string.model_cli_ok_remote else Res.string.model_cli_ok_local)
                            else -> string(Res.string.model_cli_ok_unknown)
                        },
                        small = true,
                    )
                    if (!cli.installed && cli.installable && !installing) {
                        SecondaryButton(string(Res.string.model_cli_install), onClick = onInstall)
                    }
                    val signInBelow = signInHere && cli.installed && cli.loggedIn != true
                    if ((!cli.installed || cli.loggedIn != true) && !installing && cli.hint.isNotEmpty() && !signInBelow) {
                        MutedText(cli.hint, small = true)
                    }
                    if (cli.installed && (!cli.version.isNullOrEmpty() || !cli.updateHint.isNullOrEmpty())) {
                        val parts = listOfNotNull(
                            cli.version?.takeIf { it.isNotEmpty() }?.let { string(Res.string.model_cli_version, it) },
                            cli.latestVersion?.takeIf { cli.updateAvailable && it.isNotEmpty() }?.let { string(Res.string.model_cli_update_available, it) },
                            cli.updateHint?.takeIf { it.isNotEmpty() && !cli.updatable },
                        )
                        MutedText(parts.joinToString(string(Res.string.usage_group_joiner)), small = true)
                    }
                    if (updating) {
                        MutedText(string(Res.string.model_cli_updating), small = true)
                    } else if (CliUpdateRules.showButton(cli, busy = installing)) {
                        SecondaryButton(string(Res.string.model_cli_update_button), onClick = onUpdate)
                    }
                    when (updateOutcome) {
                        is CliUpdateRules.Outcome.Updated -> MutedText(string(Res.string.model_cli_update_done, updateOutcome.product, updateOutcome.version), small = true)
                        is CliUpdateRules.Outcome.Unchanged -> MutedText(string(Res.string.model_cli_update_unchanged, updateOutcome.product), small = true)
                        is CliUpdateRules.Outcome.Failed -> ErrorText(string(Res.string.model_cli_update_failed, updateOutcome.error), small = true)
                        else -> {}
                    }
                    if (installMsg.isNotEmpty()) MutedText(installMsg, small = true)
                }
            }
            else -> {   // a state this app does not know (a newer server): its message when there is one, never an empty box
                if (download.message.isNotEmpty()) MutedText(download.message, small = true)
            }
        }
        if (error.isNotEmpty()) ErrorText(error, small = true)
    }

    if (confirmDelete) {
        CliDownloadDeleteDialog(
            displayName = displayName,
            onDelete = { withLogin ->
                confirmDelete = false
                onDelete(withLogin)
            },
            onDismiss = { confirmDelete = false },
        )
    }
}
