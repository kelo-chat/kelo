package chat.kelo.app.chat

import chat.kelo.app.my.CliDownload
import chat.kelo.app.res.*
import kotlinx.serialization.Serializable
import org.jetbrains.compose.resources.StringResource

/** GET /api/server-update/work items (update_work.py WorkItem.public). */
@Serializable
data class WorkItem(
    val kind: String = "",
    val name: String = "",
    val state: String = "",
    val at: Double? = null,
    val ref: String = "",
    val of: String = "",
)

@Serializable
data class WorkList(val items: List<WorkItem> = emptyList(), val within: Double = 0.0)

/** What the download confirm knows about running work: nothing to ask (no restart), the list, or that it could not be read. */
sealed interface WorkLook {
    data object NotAsked : WorkLook
    data class Loaded(val items: List<WorkItem>) : WorkLook
    data object Unknown : WorkLook
}

/** The first download's restart notice (owner item 17; N-3): pure rules, the same names on iOS. */
object CliRestartRules {
    /** The confirm reads the work list only when the server says this download restarts it. */
    fun asksWork(d: CliDownload?): Boolean = d?.restart == true

    /** The window is the server's own measure of the last download here (`took`), whole seconds; none: 0 (only running work). */
    fun window(d: CliDownload): Int = (d.took ?: 0.0).toInt()

    fun workPath(d: CliDownload): String = "/api/server-update/work?within=${window(d)}"

    fun kindWord(kind: String): StringResource? = when (kind) {
        "chat" -> Res.string.cli_download_work_chat
        "schedule" -> Res.string.cli_download_work_schedule
        "background" -> Res.string.cli_download_work_background
        "job" -> Res.string.cli_download_work_job
        "approval" -> Res.string.cli_download_work_approval
        "payment" -> Res.string.cli_download_work_payment
        else -> null                                  // an unknown kind: its name and state only
    }

    fun stateWord(state: String): StringResource? = when (state) {
        "running" -> Res.string.cli_download_work_running
        "waiting_owner" -> Res.string.cli_download_work_waiting
        "starts" -> Res.string.cli_download_work_starts
        else -> null                                  // an unknown state: no state part
    }

    /**
     * "<kind> · <name> (<of>) · <state>": empty parts are left out. [kind] and [state] are the already localized words (null when
     * unknown); `of` (the run that asked) is shown only for an approval.
     */
    fun line(kind: String?, item: WorkItem, state: String?): String {
        val name = item.name.takeIf { it.isNotEmpty() }?.let {
            if (item.kind == "approval" && item.of.isNotEmpty()) "$it (${item.of})" else it
        }
        return listOfNotNull(kind, name, state).joinToString(" · ")
    }

    /** "Download anyway" when work would be cut or the list could not be read; else "Download". */
    fun anyway(look: WorkLook): Boolean = look is WorkLook.Unknown || (look is WorkLook.Loaded && look.items.isNotEmpty())
}
