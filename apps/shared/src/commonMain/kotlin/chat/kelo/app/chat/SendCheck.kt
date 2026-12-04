package chat.kelo.app.chat

import chat.kelo.app.core.ApiError
import chat.kelo.app.core.KeloApi
import kotlin.coroutines.cancellation.CancellationException
import kotlin.uuid.ExperimentalUuidApi
import kotlin.uuid.Uuid
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.contentOrNull

/**
 * A message the app sent, as the check and a resend need it: its text, the app's id for it ([SendCheck.newSendId], sent as
 * client_message_id), the newest message id the app saw before it, and what else the send carried (the secret guard's [secrets], the
 * files, the answers, the auto text, the call it belongs to). Kept with the pending send, so a resend and a send after a restart are the
 * same message.
 */
@Serializable
data class SentRef(
    val text: String, val sendId: String, val afterId: Long,
    val secrets: String? = null, val files: List<MessageFile> = emptyList(), val answers: List<ReplyAnswer> = emptyList(),
    val autoText: Boolean = false, val call: String? = null,
    /** The key of this send's own bubble on screen (R6-2): a retry of the send adds its bubble only when that bubble is not there. */
    val bubble: String = "",
) {
    /** The secret guard changed the text the server gets ("mask") */
    val masked: Boolean get() = secrets == "mask"
}

/** What the server has for a message that may not have arrived. */
sealed interface SendFate {
    /** Stored. [turnId]: the reply to it, while it runs; "" when nothing runs. */
    data class Stored(val turnId: String) : SendFate
    /** Stored with no turn ever started for it (the server starts one when the same id is sent again): the app repeats the send once. */
    data object StoredNotStarted : SendFate
    /** Not stored. [runningTurn]: a chat reply running now (another one, or none: ""). */
    data class NotStored(val runningTurn: String) : SendFate
    /** The server cannot tell: no answer, a request failed, the page does not reach back far enough. */
    data object Unknown : SendFate
}

/**
 * Asks the server about a message the app sent when the answer to its send was lost. A server with message ids answers
 * GET /api/messages/by-client-id/{id}; a server without them answers 404 there, and the recent messages decide (the same user text
 * after the send). Anything that cannot be answered is [SendFate.Unknown]: the message is then never sent again from here.
 */
object SendCheck {
    /** A new id for a message: a UUID the phone makes (the server keeps it as the message's once key). */
    @OptIn(ExperimentalUuidApi::class)
    fun newSendId(): String = Uuid.random().toString()

    /**
     * An older server's answer from its recent messages: true when this user's text came after the send, false when the page reaches
     * back past the send and has no such message, null when the page cannot say (a short page is the whole conversation; a masked
     * send changed its text).
     */
    fun storedOnOldServer(page: List<StoredMessage>, ref: SentRef, pageSize: Int = ChatViewModel.PAGE): Boolean? {
        if (ref.masked) return null
        if (page.any { it.role == "user" && it.content == ref.text && it.id > ref.afterId }) return true
        val reachesBack = page.size < pageSize || page.minOf { it.id } <= ref.afterId
        return if (reachesBack) false else null
    }

    suspend fun fate(api: KeloApi, ref: SentRef): SendFate {
        val answer = try {
            api.request("GET", "/api/messages/by-client-id/${KeloApi.segment(ref.sendId)}")
        } catch (e: CancellationException) {
            throw e
        } catch (e: ApiError) {
            return if (e.status == 404) oldServer(api, ref) else SendFate.Unknown
        } catch (_: Exception) {
            return SendFate.Unknown
        }
        val o = answer as? JsonObject ?: return SendFate.Unknown
        val stored = (o["stored"] as? JsonPrimitive)?.booleanOrNull ?: return SendFate.Unknown
        if (!stored) {
            if ((o["pending"] as? JsonPrimitive)?.booleanOrNull == true) return SendFate.Unknown   // its POST is being handled now
            return notStored(api)
        }
        if ((o["state"] as? JsonPrimitive)?.contentOrNull == "not_started") return SendFate.StoredNotStarted
        val turn = if ((o["state"] as? JsonPrimitive)?.contentOrNull == "running") (o["turn_id"] as? JsonPrimitive)?.contentOrNull.orEmpty() else ""
        return stored(api, turn)
    }

    private suspend fun oldServer(api: KeloApi, ref: SentRef): SendFate {
        val page = try {
            api.get<List<StoredMessage>>("/api/messages?limit=${ChatViewModel.PAGE}")
        } catch (e: CancellationException) {
            throw e
        } catch (_: Exception) {
            return SendFate.Unknown
        }
        return when (storedOnOldServer(page, ref)) {
            true -> stored(api, "")
            false -> notStored(api)
            null -> SendFate.Unknown
        }
    }

    /** Stored: the reply runs when the server says so (its turn id), else the status says whether a chat reply runs for it. */
    private suspend fun stored(api: KeloApi, turn: String): SendFate {
        if (turn.isNotEmpty()) return SendFate.Stored(turn)
        return SendFate.Stored(runningChat(api) ?: "")   // status unreachable: the stored message is loaded, no reply followed
    }

    private suspend fun notStored(api: KeloApi): SendFate {
        val running = runningChat(api) ?: return SendFate.Unknown
        return SendFate.NotStored(running)
    }

    /** The id of a chat reply running now ("" none); null when the server cannot be asked. */
    private suspend fun runningChat(api: KeloApi): String? = try {
        api.get<AgentStatus>("/api/agent/status").running.firstOrNull { it.source == "chat" }?.turnId.orEmpty()
    } catch (e: CancellationException) {
        throw e
    } catch (_: Exception) {
        null
    }
}

/** The send a row of the chat stands for (a send that failed: not sent, may be sent, or refused by the server), null for any other row. */
internal fun sendRefOf(row: ChatItem): SentRef? = when (val e = (row as? ChatItem.Error)?.error) {
    is ChatError.NotSent -> e.ref
    is ChatError.MaybeSent -> e.ref
    is ChatError.Message -> e.ref
    is ChatError.StoredNoReply -> e.ref
    else -> null
}
