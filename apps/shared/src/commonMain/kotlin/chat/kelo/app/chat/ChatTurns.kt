package chat.kelo.app.chat

import chat.kelo.app.core.ApiError
import chat.kelo.app.upload.UploadLimits
import java.util.TimeZone
import kotlin.coroutines.cancellation.CancellationException
import kotlinx.coroutines.Job
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch

/** A reply: sending a message, following the turn on the server (events, phase, the end) and the Stop button. */
internal class ChatTurns(
    private val host: ChatHost, private val sync: ChatSync, private val history: ChatHistory, private val draft: ChatDraft,
) {

    private var turn: Job? = null
    /** The call whose turn runs now (null: none), and whether that call turn has had no answer yet */
    private var turnCall: String? = null
    private var callQuiet = false   // this call turn has had no answer yet

    // ---- a reply
    /** The reply being followed put answer buttons under its message */
    private var repliesCame = false

    private fun apply(ev: TurnEvent, call: String?) {
        if (call != null && chat.kelo.app.call.CallRules.isAnswer(ev)) callQuiet = false
        host.state.update {
            it.copy(
                phase = if (it.phase == null) null else ChatReducer.phase(it.phase, ev, host.now()),
                items = ChatReducer.apply(it.items, ev, host.now(), host::key).let { next -> if (call == null) next else CallCards.tagNew(it.items, next, call) },
            )
        }
        if (ev is TurnEvent.Error || ev is TurnEvent.StepLimit) host.events.tryEmit(ChatEvent.ERROR)
        if (ev is TurnEvent.PaymentAuto) host.events.tryEmit(ChatEvent.PAYMENT_AUTO)
        if (ev is TurnEvent.Followup) sync.loadFollowups()
        if (ev is TurnEvent.NestChanged) chat.kelo.app.shell.NestLive.changed(ev.id)   // an open Nest screen reloads at once
        if (ev is TurnEvent.HumanCheck) sync.refreshAsks(force = true)   // the hand-over card (or its folded line) at the bottom, at once
        if (ev is TurnEvent.Replies || ev is TurnEvent.Comparison) repliesCame = true
        if (ev is TurnEvent.PaymentStepChanged) host.state.update { it.copy(paymentSteps = PaymentStepRules.upsert(it.paymentSteps, ev.step)) }
        if (ev is TurnEvent.PinNeeded) host.state.update { it.copy(pinNeeds = PaymentStepRules.pinUpsert(it.pinNeeds, ev.need)) }
        host.activity?.let {
            it.turnLine.value = AgentActivityRules.next(it.turnLine.value, ev)
            it.turnKind.value = AgentActivityRules.turnKind(it.turnKind.value, ev)
        }
        host.watch?.event(ev)
        host.turnEvents.tryEmit(ev)
        host.callTurnEvents.tryEmit(chat.kelo.app.call.CallTurnEvent(call, ev))
    }

    /**
     * Sends [given] (a card's "에이전트에게 알리기", or 다시 시도) or the typed text; the typed text takes the uploaded attachments
     * along ([words] names them in the message), and they leave the tray. [answers]: the quick-reply fields [given] answers.
     */
    fun send(given: String? = null, words: AttachmentWords? = null, answers: List<ReplyAnswer> = emptyList()) {
        val s = host.state.value
        if (s.busy || s.secretAsk != null || s.consentAsk != null || (given == null && s.uploading)) return
        // the list is a window around an opened message: the newest page comes back first, so the message lands at the end
        if (s.hasNewer) {
            host.scope.launch { history.toNewest(); sendNow(given, words, answers) }
            return
        }
        sendNow(given, words, answers)
    }

    private fun perMessage(): Int? {
        val limits = runCatching { host.sessions.uploader().limitsNow() }.getOrNull() ?: return UploadLimits.OLD_SERVER_PER_MESSAGE
        return limits.perMessage
    }

    private fun sendNow(given: String?, words: AttachmentWords?, answers: List<ReplyAnswer>) {
        val s = host.state.value
        if (s.busy || s.secretAsk != null || s.consentAsk != null || (given == null && s.uploading)) return
        val perMessage = perMessage()
        val sending = if (given == null && words != null) TrayRules.toSend(s.ready.filter { it.stored != null }, perMessage) else emptyList()
        val keep = s.ready.filter { it.stored != null }.map { it.id }.toSet() - sending.map { it.id }.toSet()
        val names = sending.mapNotNull { it.stored }
        val text = if (given != null) given.trim() else if (words != null) AttachmentText.compose(s.input, names, words) else s.input.trim()
        if (text.isEmpty()) return
        // the files go with the message (the server keeps them with it, chat_attachments.py); nothing typed = the app's own sentence
        val files = sending.map { a -> MessageFile(name = a.name, path = a.stored.orEmpty(), kind = if (a.image) "image" else "document") }
        start(text, fromComposer = given == null, tookAttachments = given == null && words != null, answers = answers, secrets = null,
            files = files, autoText = files.isNotEmpty() && s.input.isBlank(), keepInTray = keep)
    }

    /** The uploaded files waiting in the tray, as a message's files (a held-back message sent again takes them along). */
    fun trayFiles(took: Boolean): List<MessageFile> = if (!took) emptyList() else
        TrayRules.toSend(host.state.value.ready.filter { it.stored != null }, perMessage())
            .map { a -> MessageFile(name = a.name, path = a.stored.orEmpty(), kind = if (a.image) "image" else "document") }

    fun trayKeep(took: Boolean): Set<String> {
        if (!took) return emptySet()
        val ready = host.state.value.ready.filter { it.stored != null }
        val sending = TrayRules.toSend(ready, perMessage())
        return ready.map { it.id }.toSet() - sending.map { it.id }.toSet()
    }

    /**
     * Starts the reply to [text]. [secrets] = [SecretGuard.ALLOW] only when the owner chose "Send as is" on the secret sheet. When
     * the server holds the message back for a secret (409), its bubble goes again, the composer and the attachments come back as
     * they were, and [ChatState.secretAsk] opens the sheet.
     */
    fun start(
        text: String, fromComposer: Boolean, tookAttachments: Boolean, answers: List<ReplyAnswer>, secrets: String?,
        files: List<MessageFile> = emptyList(), autoText: Boolean = false, call: String? = null, amend: Boolean = false,
        keepInTray: Set<String> = emptySet(),
    ) {
        val api = runCatching { host.api() }.getOrNull() ?: return
        val before = host.state.value
        val bubble = host.key()
        host.state.update {
            it.copy(
                input = if (fromComposer) "" else it.input,
                attachments = if (tookAttachments) it.attachments.filter { a -> a.id in keepInTray } else it.attachments,
                busy = true,
                phase = Phase(PhaseKind.WAITING, since = host.now()),
                items = it.items + ChatItem.Msg(bubble, mine = true, text = text, at = host.now(), files = files, autoText = autoText, fromCall = call != null, callId = call),
            )
        }
        if (fromComposer) draft.cleared()
        host.events.tryEmit(ChatEvent.SENT)
        host.activity?.following?.value = true
        host.stir()
        host.activity?.turnLine?.value = null
        host.activity?.turnKind?.value = TurnKind.Thinking
        host.watch?.started()
        host.watch?.stopWith { stop() }
        var finished = false
        var failed = false
        turnCall = call
        callQuiet = call != null
        turn = host.scope.launch {
            try {
                TurnFollower(KeloTurnApi(api, host.canCall, amend = amend)).talk(text, TimeZone.getDefault().id, answers, secrets, files.map { it.path }, autoText, call = call) { ev -> apply(ev, call) }
                finished = true
            } catch (e: CancellationException) {
                throw e
            } catch (e: ApiError) {
                val held = if (secrets == null) SecretGuard.of(e) else null
                if (held != null) {   // nothing was sent to the model or stored: no bubble left behind, the text back where it was
                    if (call != null) host.callTurnEvents.tryEmit(chat.kelo.app.call.CallTurnEvent(call, chat.kelo.app.chat.TurnEvent.Error(""), questionOpen = true))
                    host.fresh -= bubble
                    host.state.update { st ->
                        st.copy(
                            items = st.items.filterNot { it.key == bubble },
                            input = if (fromComposer) before.input else st.input,
                            attachments = if (tookAttachments) before.attachments + st.attachments.filter { a -> before.attachments.none { it.id == a.id } } else st.attachments,
                            secretAsk = SecretAsk(
                                held, text, answers, fromComposer, tookAttachments,
                                composer = if (fromComposer) before.input else "",
                                composerSpans = if (fromComposer) SecretGuard.composerSpans(before.input, held.spans) else emptyList(),
                            ),
                        )
                    }
                    return@launch
                }
                val consent = AiConsent.of(e)
                if (consent != null) {   // nobody agreed yet: nothing was stored or sent; the text goes back and the question opens
                    if (call != null) host.callTurnEvents.tryEmit(chat.kelo.app.call.CallTurnEvent(call, chat.kelo.app.chat.TurnEvent.Error(""), questionOpen = true))
                    host.fresh -= bubble
                    host.state.update { st ->
                        st.copy(
                            items = st.items.filterNot { it.key == bubble },
                            input = if (fromComposer) before.input else st.input,
                            attachments = if (tookAttachments) before.attachments + st.attachments.filter { a -> before.attachments.none { it.id == a.id } } else st.attachments,
                            consentAsk = ConsentAsk(consent, text, answers, fromComposer, tookAttachments, secrets),
                        )
                    }
                    return@launch
                }
                failed = true
                host.addError(
                    when {
                        e.isNetwork -> ChatError.Network
                        // only the server's "no model chosen" answer; any other 400 says its own words
                        e.status == 400 && (e.detailJson?.get("code") as? kotlinx.serialization.json.JsonPrimitive)?.content == "model_required" ->
                            ChatError.PickModel(e.detail)
                        else -> ChatError.Message(e.detail)
                    },
                )
            } catch (e: Exception) {
                failed = true
                host.addError(ChatError.Message(e.message ?: e.javaClass.simpleName))
            } finally {
                when {
                    finished -> host.watch?.finished(true)
                    failed -> host.watch?.finished(false)
                    else -> host.watch?.cancelled()
                }
                turn = null
                turnCall = null
                callQuiet = false
                host.activity?.turnLine?.value = null
                host.activity?.turnKind?.value = TurnKind.Thinking
                host.activity?.following?.value = false
                host.stir()   // the reply's end starts the quiet time before the character may sleep
                // the reply came in: the character cheers for a moment
                if (finished) host.activity?.doneAt?.value = host.platform.uptimeMs()
                // questions nobody answered are denied by the server once the reply is over
                host.state.update { it.copy(busy = false, phase = null, items = ChatReducer.endTurn(it.items), secrets = chat.kelo.app.chat.vault.SecretRules.settled(it.secrets)) }
                if (finished) host.events.tryEmit(ChatEvent.REPLY_DONE)
                // the answer buttons and cards ride on the stored message, and the stored text is the tidier one (the lead-in lines before
                // tool steps are dropped, server reply_text.py): after every finished reply the newest page is loaded again and swaps in
                // place (the streamed rows keep their keys, [ChatHistory.mergeStored])
                if (repliesCame || finished) {
                    repliesCame = false
                    host.scope.launch { runCatching { history.reloadNow(afterReply = finished) } }
                } else {
                    history.remember()   // this phone's own messages are already on screen: do not reload them
                }
                sync.loadFollowups()
                sync.refreshAsks()
                sync.refreshSecrets()
            }
        }
    }

    /**
     * Follows a reply the server started by itself for this phone (a secure entry saved after the reply that asked had ended): the
     * same status line, events and end as a reply sent from here, without a bubble of the user's own.
     */
    fun followTurn(turnId: String, call: String? = null): Boolean {
        val api = runCatching { host.api() }.getOrNull() ?: return false
        if (host.state.value.busy) return false
        host.state.update { it.copy(busy = true, phase = Phase(PhaseKind.WAITING, since = host.now())) }
        host.activity?.following?.value = true
        host.activity?.turnLine?.value = null
        host.activity?.turnKind?.value = TurnKind.Thinking
        host.stir()
        var finished = false
        turnCall = call
        callQuiet = false
        turn = host.scope.launch {
            try {
                TurnFollower(KeloTurnApi(api, host.canCall)).follow(turnId) { ev -> apply(ev, call) }
                finished = true
            } catch (e: CancellationException) {
                throw e
            } catch (e: ApiError) {
                if (e.status != 404) host.addError(if (e.isNetwork) ChatError.Network else ChatError.Message(e.detail))
            } catch (e: Exception) {
                host.addError(ChatError.Message(e.message ?: e.javaClass.simpleName))
            } finally {
                turn = null
                turnCall = null
                host.activity?.turnLine?.value = null
                host.activity?.following?.value = false
                host.stir()
                if (finished) host.activity?.doneAt?.value = host.platform.uptimeMs()
                host.state.update { it.copy(busy = false, phase = null, items = ChatReducer.endTurn(it.items), secrets = chat.kelo.app.chat.vault.SecretRules.settled(it.secrets)) }
                if (finished) host.events.tryEmit(ChatEvent.REPLY_DONE)
                history.remember()
                sync.loadFollowups()
                sync.refreshSecrets()
            }
        }
        return true
    }

    /** The owner went on talking before this call turn answered: the turn stops and the owner's bubble of it goes (the call sends the
     *  words again with the rest, as an amend). False when it is not this call's turn, or anything of the answer came. */
    fun takeBack(callId: String): Boolean {
        if (!host.state.value.busy || turnCall != callId || !callQuiet || turn == null) return false
        callQuiet = false
        host.state.update { st ->
            val i = st.items.indexOfLast { it is ChatItem.Msg }
            val m = st.items.getOrNull(i) as? ChatItem.Msg
            if (m != null && m.mine && m.callId == callId) st.copy(items = st.items.filterIndexed { j, _ -> j != i }) else st
        }
        stop()
        return true
    }

    /** The Stop button: cancelling the reply tells the server to stop (DELETE /api/turns/{id}). */
    fun stop() {
        turn?.cancel()
    }
}
