package chat.kelo.app.chat

import chat.kelo.app.core.KeloApi
import chat.kelo.app.core.ApiError
import chat.kelo.app.my.CliDownload
import chat.kelo.app.my.CliStatus
import chat.kelo.app.my.ProviderDetail
import chat.kelo.app.res.*
import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.JsonObject
import org.jetbrains.compose.resources.StringResource
import kotlin.math.ceil
import kotlin.math.max

/** DELETE /api/providers/{name}/download answer: {ok, fallback_cleared, background_cleared, download}. The result of the removal
 *  (login_removed, warning, a failed removal's error) is in `download`, read when the follow ends (CliDownload). */
@Serializable
data class CliDeleteResult(
    val ok: Boolean = false,
    @SerialName("fallback_cleared") val fallbackCleared: Boolean = false,
    @SerialName("background_cleared") val backgroundCleared: Boolean = false,
    val download: CliDownload? = null,
)

/** Pure rules for subscription models in-app download, dialog display, and delete checks. */
object CliDownloadRules {
    enum class LineKind { Size, Time }

    data class Line(val kind: LineKind, val bytes: Long? = null, val seconds: Double? = null)

    /** Only absent or failed sidecars that can be managed offer the download prompt. */
    fun offered(d: CliDownload?): Boolean =
        d != null && d.canManage && (d.state == "absent" || d.state == "failed")

    fun offered(p: ProviderDetail): Boolean = offered(p.download)
    fun offered(p: ProviderInfo): Boolean = offered(p.download)

    /** Size and time lines for the confirmation dialog: only shown when real numbers are measured. */
    fun lines(d: CliDownload): List<Line> = buildList {
        if (d.size != null) add(Line(LineKind.Size, bytes = d.size))
        if (d.took != null) add(Line(LineKind.Time, seconds = d.took))
    }

    /**
     * Elapsed time in whole minutes, rounded up, at least 1; null when the server gave no start (null, 0 or not a positive number).
     * It subtracts the server's start from the device clock ([now]): the server sends no "now" in the download view, so a device
     * clock that is far off shows wrong minutes (a server field for the time would avoid it; not in this card).
     */
    fun elapsedMinutes(startedAt: Double?, now: Double): Int? {
        if (startedAt == null || !(startedAt > 0.0) || startedAt.isInfinite()) return null
        val diff = max(0.0, now - startedAt)
        return ceil(diff / 60.0).toInt().coerceAtLeast(1)
    }

    /**
     * A read that failed with [status] can still succeed later (no connection, a timeout, a busy or restarting server): the follow
     * goes on. Any other refusal (401, 403, 404, ...) cannot change by waiting: the follow ends and says why.
     */
    fun transientRead(status: Int): Boolean =
        status == ApiError.NO_RESPONSE || status == 408 || status == 429 || status >= 500

    /** String resource for the current download step. */
    fun stepResource(step: String?): StringResource = when (step) {
        "preparing" -> Res.string.cli_download_step_preparing
        "building" -> Res.string.cli_download_step_building
        "starting" -> Res.string.cli_download_step_starting
        "restarting" -> Res.string.cli_download_step_restarting      // the server restarts once (the updater's step A)
        else -> Res.string.cli_download_step_preparing
    }

    /** Cancel is drawn while a download runs, except during the server's restart: a DELETE then still works (it acts after it). */
    fun cancelShown(d: CliDownload): Boolean = d.step != "restarting"

    fun isMainModel(codeOrDetail: String?): Boolean =
        codeOrDetail?.contains("main_model_uses_download") == true

    /** Maps a delete refusal reason code to its localized string resource, if known. */
    fun deleteError(codeOrDetail: String?): StringResource? =
        if (isMainModel(codeOrDetail)) Res.string.cli_download_delete_main else null

    /** The delete dialog's "also delete the sign-in" checkbox starts here every time it opens (owner Q2 = c: off). */
    const val LOGIN_DEFAULT = false

    fun deleteQuery(withLogin: Boolean): String =
        if (withLogin) "?login=1" else ""

    /** A job runs only while `downloading` / `removing`; any other state (also an unknown one) ends the follow. */
    fun finished(d: CliDownload): Boolean =
        d.state != "downloading" && d.state != "removing"

    /** The reason shown in the box: a failed download, or a delete that did not finish (the server then keeps `ready`). */
    fun errorShown(d: CliDownload): String? =
        d.error?.takeIf { it.isNotEmpty() && d.state in setOf("failed", "ready", "absent") }

    /** The states this app knows how to draw; any other is shown with the server's message only (never an empty box). */
    val KNOWN = setOf("absent", "downloading", "removing", "ready", "failed", "unavailable", "local")

    /**
     * A picker moved to [p] (main, fallback or background, on the model page and in the chat sheet): the download confirm opens
     * once per pick when it can be downloaded here. The same provider picked again (a model change inside it) asks nothing.
     */
    fun askOnPick(before: String, after: String, p: ProviderInfo?): Boolean = after != before && p != null && offered(p)

    /**
     * One download box per CLI on the model page: a picker's box is drawn only when its provider is not already boxed above it
     * ([shownBefore] are the providers of the boxes drawn earlier: main, then fallback). The first picker that shows a CLI keeps it.
     */
    fun pickedBoxShown(shownBefore: List<String>, picked: String): Boolean = picked !in shownBefore

    /** The download box is drawn under every picker whose provider has a download object (the main page's box keeps its cli). */
    fun boxShown(p: ProviderInfo?): Boolean = p?.download != null

    /** The picker's "not ready yet: add an API key or sign in" line is for other providers: a download box says what to do. */
    fun notReadyLine(p: ProviderInfo?): Boolean = p != null && p.configured == false && p.download == null

    /** The failed state's line: the server's sentence, or the app's own "did not finish" when the server sent none. */
    fun failedText(d: CliDownload): String? = errorShown(d)

    /** A Cancel that came after the download had finished: said once next to the ready box (the server keeps it until the next job). */
    fun lateCancelShown(d: CliDownload): Boolean = d.state == "ready" && d.cancelLate

    /**
     * The server says why and cannot be reached: its hint (the one sentence for the owner) is shown alone, not with the
     * "not answering" line too.
     */
    fun hintOnly(cli: CliStatus): Boolean = !cli.installed && cli.remote && cli.hint.isNotEmpty()

    /** What a finished delete left behind, shown as a muted line under the box. */
    fun warningShown(d: CliDownload): String? =
        d.warning?.takeIf { it.isNotEmpty() && d.state in setOf("ready", "absent") }
}

/** HTTP endpoints for managing Claude / Antigravity CLI downloads (the follow is CliDownloadFlow's). */
class CliDownloadApi(private val api: KeloApi) {
    suspend fun view(name: String): CliDownload =
        api.get("/api/providers/${KeloApi.segment(name)}/download")

    suspend fun start(name: String): CliDownload =
        api.post("/api/providers/${KeloApi.segment(name)}/download", JsonObject(emptyMap()))

    suspend fun remove(name: String, withLogin: Boolean = false): CliDeleteResult =
        api.delete("/api/providers/${KeloApi.segment(name)}/download${CliDownloadRules.deleteQuery(withLogin)}")

    companion object {
        const val POLL_MS = 2_000L
    }
}
