package chat.kelo.app.chat

import chat.kelo.app.res.*
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import org.jetbrains.compose.resources.StringResource

/** Why a reply is reported; [wire] is what the server takes. */
enum class ReportReason(val wire: String, val label: StringResource) {
    HARMFUL("harmful", Res.string.report_reason_harmful),
    INACCURATE("inaccurate", Res.string.report_reason_inaccurate),
    PRIVACY("privacy", Res.string.report_reason_privacy),
    OTHER("other", Res.string.report_reason_other);

    companion object {
        fun of(wire: String): ReportReason? = entries.firstOrNull { it.wire == wire }
    }
}

/** What the sheet holds; kept when sending fails or the sheet is closed, so the report can be sent again later. */
data class ReportDraft(val reason: ReportReason? = null, val comment: String = "", val includeAsked: Boolean = false)

/** The report's texts and request body, apart from the UI so they can be tested. Nothing but these fields leaves the phone. */
object ReportRules {
    /** The server keeps the first 8000 characters of a reply (reports.py MAX_REPLY); the sheet says so when a reply is longer. */
    const val MAX_REPLY = 8000   // OPEN: code constant server reports.py MAX_REPLY, not a provable source kind
    /** The server keeps the first 4000 characters of the earlier question and 1000 of the comment (reports.py MAX_ASKED, MAX_COMMENT):
     *  a longer one is sent in part and the sheet says so, so the report is never refused for length. OPEN: code constants, no source. */
    const val MAX_ASKED = 4000
    const val MAX_COMMENT = 1000

    /** The whole reply of [key], without Markdown marks, as the user saw it. */
    fun replyText(items: List<ChatItem>, key: String): String? {
        val m = items.firstOrNull { it.key == key } as? ChatItem.Msg ?: return null
        if (m.mine) return null
        return Markdown.splitBubbles(m.text).joinToString("\n\n") { Markdown.plain(it) }.ifBlank { null }
    }

    /** The user's own message right before the reply [key] (the one it answered), or null. */
    fun askedBefore(items: List<ChatItem>, key: String): String? {
        val at = items.indexOfFirst { it.key == key }
        if (at <= 0) return null
        val asked = items.subList(0, at).lastOrNull { it is ChatItem.Msg && it.mine } as? ChatItem.Msg ?: return null
        return asked.text.trim().ifBlank { null }
    }

    fun canSend(d: ReportDraft): Boolean = d.reason != null

    fun askedCut(asked: String?): Boolean = (asked?.length ?: 0) > MAX_ASKED
    fun commentCut(comment: String): Boolean = comment.trim().length > MAX_COMMENT

    /** True when the reply is longer than the part the server keeps: the sheet says which part is sent. */
    fun replyCut(reply: String): Boolean = reply.length > MAX_REPLY

    /** POST /api/reports: the reason, the comment if any, the reply, the user's message only when ticked, and the app version. */
    fun body(d: ReportDraft, reply: String, asked: String?, appVersion: String): JsonObject = buildJsonObject {
        put("reason", (d.reason ?: ReportReason.OTHER).wire)
        put("reply", reply.take(MAX_REPLY))
        d.comment.trim().takeIf { it.isNotEmpty() }?.let { put("comment", it.take(MAX_COMMENT)) }
        if (d.includeAsked && !asked.isNullOrBlank()) put("asked", asked.take(MAX_ASKED))
        put("app_version", appVersion)
    }
}

