package chat.kelo.app.chat

import chat.kelo.app.core.ApiError
import chat.kelo.app.upload.UploadLimits
import java.util.TimeZone
import kotlin.coroutines.cancellation.CancellationException
import chat.kelo.app.Caches
import chat.kelo.app.chat.vault.SecretRules
import chat.kelo.app.core.KeloApi
import kotlinx.coroutines.Job
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.withTimeoutOrNull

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
        if (ev is TurnEvent.Replies || ev is TurnEvent.Comparison || ev is TurnEvent.Trip) repliesCame = true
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
     * they were, and [ChatState.secretAsk] opens the sheet. A message too long for the model (413) comes back the same way, with
     * the server's sentence as the error.
     */
    fun start(
        text: String, fromComposer: Boolean, tookAttachments: Boolean, answers: List<ReplyAnswer>, secrets: String?,
        files: List<MessageFile> = emptyList(), autoText: Boolean = false, call: String? = null, amend: Boolean = false,
        keepInTray: Set<String> = emptySet(), sendId: String = host.newSendId(), afterId: Long = newestStoredId(),
        repeated: Boolean = false, bubbleKey: String? = null,
    ) {
        val api = runCatching { host.api() }.getOrNull() ?: return
        // the message's own bubble: a retry passes the key its first start made, so it is never a second bubble (R6-2)
        val bubble = bubbleKey ?: host.key()
        // the message's id for the server ([SendCheck]): the same id never makes a second message or turn
        val ref = SentRef(text = text, sendId = sendId, afterId = afterId, secrets = secrets, files = files, answers = answers, autoText = autoText, call = call, bubble = bubble)
        val before = host.state.value
        host.state.update {
            it.copy(
                input = if (fromComposer) "" else it.input,
                attachments = if (tookAttachments) it.attachments.filter { a -> a.id in keepInTray } else it.attachments,
                busy = true,
                phase = Phase(PhaseKind.WAITING, since = host.now()),
                // a repeat, or a retry whose bubble is still on screen, adds none (iPhone: ChatModel.start skips it the same way)
                items = if (repeated || it.items.any { m -> m.key == bubble }) it.items
                    else it.items + ChatItem.Msg(bubble, mine = true, text = text, at = host.now(), files = files, autoText = autoText, fromCall = call != null, callId = call),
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
        // the send is kept until the server has it or it is known not to have it ([pendingKeep]); a kill meanwhile is checked on the next start
        inFlight += sendId
        pendingKeep(ref)
        turn = host.scope.launch {
            val line = LineWatch()
            val lineJob = watchLine(line)
            try {
                // a reply that ends while the phone is away ([FollowEnd.EndedAway]) is finished too: its stored answer is loaded below
                follower(api, amend).talk(
                    text, TimeZone.getDefault().id, answers, secrets, files.map { it.path }, autoText, call = call, line = line,
                    onId = { id -> host.sessions.keep(Caches.FOLLOWING, id) }, clientMessageId = sendId,
                ) { ev -> apply(ev, call) }
                finished = true
            } catch (e: CancellationException) {
                pendingForget(sendId)   // the owner stopped it (or the screen went): nothing is left to check
                throw e
            } catch (e: ApiError) {
                if (e.code == "message_too_long") {   // the server's window check: nothing was stored or sent; the text goes back, the sentence says why
                    if (call != null) host.callTurnEvents.tryEmit(chat.kelo.app.call.CallTurnEvent(call, chat.kelo.app.chat.TurnEvent.Error(""), questionOpen = true))
                    host.fresh -= bubble
                    host.state.update { st ->
                        st.copy(
                            items = st.items.filterNot { it.key == bubble },
                            input = if (fromComposer) before.input else st.input,
                            attachments = if (tookAttachments) before.attachments + st.attachments.filter { a -> before.attachments.none { it.id == a.id } } else st.attachments,
                        )
                    }
                    failed = true
                    host.addError(ChatError.Message(e.detail))
                    return@launch
                }
                val held = if (secrets == null) SecretGuard.of(e) else null
                if (held != null) {   // nothing was sent to the model or stored: no bubble left behind, the text back where it was
                    pendingForget(sendId)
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
                    pendingForget(sendId)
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
                if (!e.transient) {   // a 4xx: the server's own words, no lookup; its 다시 시도 sends the same id again (the server keeps one message)
                    pendingForget(sendId)
                    failed = true
                    host.addError(
                        // only the server's "no model chosen" answer; any other 4xx says its own words
                        if (e.status == 400 && (e.detailJson?.get("code") as? kotlinx.serialization.json.JsonPrimitive)?.content == "model_required")
                            ChatError.PickModel(e.detail) else ChatError.Message(e.detail, ref),
                    )
                    return@launch
                }
                // a transient failure (no answer, 5xx, 408, 429) may have reached the server: the server decides ([settle]), never a resend from here
                val o = sendFailed(api, ref, call, repeated)
                finished = o is Outcome.Followed && o.finished
                failed = !(finished || o is Outcome.Loaded || (o is Outcome.StoredNoTurn && !repeated))
            } catch (e: Exception) {
                val o = sendFailed(api, ref, call, repeated)
                finished = o is Outcome.Followed && o.finished
                failed = !(finished || o is Outcome.Loaded || (o is Outcome.StoredNoTurn && !repeated))
            } finally {
                when {
                    finished -> host.watch?.finished(true)
                    failed -> host.watch?.finished(false)
                    else -> host.watch?.cancelled()
                }
                if (finished) pendingForget(sendId)
                inFlight -= sendId
                if (repeated) repeating -= sendId   // the repeat's turn ended: a later check may repeat again (R6-M1)
                lineJob.cancel()
                host.sessions.keep(Caches.FOLLOWING, "")   // the reply is over: nothing to pick up again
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
                host.state.update { it.copy(busy = false, reconnecting = false, phase = null, items = ChatReducer.endTurn(it.items), secrets = SecretRules.settled(it.secrets)) }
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
            val line = LineWatch()
            val lineJob = watchLine(line)
            try {
                follower(api).follow(turnId, line) { ev -> apply(ev, call) }
                finished = true
            } catch (e: CancellationException) {
                throw e
            } catch (e: ApiError) {
                if (e.status != 404) host.addError(if (e.isNetwork) ChatError.Network else ChatError.Message(e.detail))
            } catch (e: Exception) {
                host.addError(ChatError.Message(e.message ?: e.javaClass.simpleName))
            } finally {
                lineJob.cancel()
                host.sessions.keep(Caches.FOLLOWING, "")
                turn = null
                turnCall = null
                host.activity?.turnLine?.value = null
                host.activity?.following?.value = false
                host.stir()
                if (finished) host.activity?.doneAt?.value = host.platform.uptimeMs()
                host.state.update { it.copy(busy = false, reconnecting = false, phase = null, items = ChatReducer.endTurn(it.items), secrets = SecretRules.settled(it.secrets)) }
                if (finished) host.events.tryEmit(ChatEvent.REPLY_DONE)
                // the reply's stored text and its cards come in place of the streamed rows (the same end as a reply sent here)
                host.scope.launch { runCatching { if (finished) history.reloadNow(afterReply = true) else history.remember() } }
                sync.loadFollowups()
                sync.refreshSecrets()
            }
        }
        return true
    }

    // ---- the line to the server, the turn state, and picking a reply up again

    /** The follower's line callbacks: whether the line is down now (cleared when a sign of life comes back). */
    private inner class LineWatch : FollowLine {
        @Volatile var isDown = false
        override fun down() { isDown = true }
        override fun up() {
            isDown = false
            host.state.update { if (it.reconnecting) it.copy(reconnecting = false) else it }
        }
    }

    /**
     * Re-checks the line each second and at every wake while a reply is followed ([LineDownTimer]): the status line shows "reconnecting"
     * only after the line has been down for [ReconnectRules.NOTICE_AFTER_MS] of time on screen.
     */
    private fun watchLine(line: LineWatch): Job = host.scope.launch {
        val timer = LineDownTimer()
        var last = host.platform.uptimeMs()
        while (true) {
            val now = host.platform.uptimeMs()
            val on = timer.tick(now - last, down = line.isDown, visible = host.platform.visible())
            last = now
            host.state.update { if (it.reconnecting == on) it else it.copy(reconnecting = on) }
            // OPEN: not owner-decided (the 1 s watch tick); the value stays until the owner decides
            withTimeoutOrNull(1_000) { host.wakes.first() }
        }
    }

    /** The follower for this phone: sockets are cut and reopened at a wake, a backoff ends at a wake, breaks count only on screen. */
    private fun follower(api: KeloApi, amend: Boolean = false): TurnFollower = TurnFollower(
        KeloTurnApi(api, host.canCall, amend = amend),
        visible = host.platform::visible,
        wake = { host.wakes.first() },
        sleep = { ms -> withTimeoutOrNull(ms) { host.wakes.first() } },
    )

    /** The turns the server runs now (GET /api/agent/status, running). Throws when the server cannot be asked. */
    private suspend fun runningTurns(api: KeloApi): List<RunningTurn> = api.get<AgentStatus>("/api/agent/status").running

    /** Follows a reply the server started for this phone ([followTurn] without its bubble). True when the reply is over. */
    private suspend fun followRunning(api: KeloApi, turnId: String, call: String?, line: FollowLine): Boolean = try {
        follower(api).follow(turnId, line) { ev -> apply(ev, call) }
        true
    } catch (e: CancellationException) {
        throw e
    } catch (e: ApiError) {
        if (e.status != 404) host.addError(ChatError.Message(e.detail))
        false
    } catch (e: Exception) {
        host.addError(ChatError.Message(e.message ?: e.javaClass.simpleName))
        false
    }

    /** What a send that may not have reached the server does now ([settle]). */
    private sealed interface Outcome {
        /** A reply was followed (to its end, or to a stop, or until it failed) */
        data class Followed(val finished: Boolean) : Outcome
        /** Stored, nothing running: the newest page shows it */
        data object Loaded : Outcome
        /** Not stored and nothing running: it was not sent */
        data object NotSent : Outcome
        /** Stored, and no turn was ever started for it: the app repeats the send once, with the same id ([repeatOnce]) */
        data object StoredNoTurn : Outcome
        /** The server cannot tell (no answer, no list, no status) */
        data object Unknown : Outcome
    }

    /** Follows the reply [turnId] with its own status-line watch; true when it ended. */
    private suspend fun followWatched(api: KeloApi, turnId: String, call: String?): Boolean {
        val line = LineWatch()
        val job = watchLine(line)
        try {
            return followRunning(api, turnId, call, line)
        } finally {
            job.cancel()
        }
    }

    /**
     * The table for a send that may not have reached the server: a stored message with a reply running is followed, a stored one with
     * nothing running is loaded; a message not stored is followed when another chat reply runs (then checked once more), otherwise it
     * was not sent. Nothing is sent from here.
     */
    private suspend fun settle(api: KeloApi, ref: SentRef, call: String?): Outcome = when (val fate = SendCheck.fate(api, ref)) {
        is SendFate.Stored ->
            if (fate.turnId.isEmpty()) Outcome.Loaded else Outcome.Followed(followWatched(api, fate.turnId, call))
        is SendFate.NotStored -> if (fate.runningTurn.isEmpty()) Outcome.NotSent else {
            followWatched(api, fate.runningTurn, call)
            when (SendCheck.fate(api, ref)) {   // the reply that ran is over: one more check, never a second follow
                is SendFate.Stored -> Outcome.Loaded
                is SendFate.NotStored -> Outcome.NotSent
                SendFate.StoredNotStarted -> Outcome.StoredNoTurn
                SendFate.Unknown -> Outcome.Unknown
            }
        }
        SendFate.StoredNotStarted -> Outcome.StoredNoTurn
        SendFate.Unknown -> Outcome.Unknown
    }

    /**
     * A send whose answer was lost or failed ([ApiError], any other failure): [settle] decides what the server has, and the row says it
     * (a stored message leaves no row; "not sent" and "may be sent" keep their row until the send is delivered or checked again).
     */
    private suspend fun sendFailed(api: KeloApi, ref: SentRef, call: String?, repeated: Boolean): Outcome = settle(api, ref, call).also { o ->
        when (o) {
            is Outcome.Followed -> pendingForget(ref.sendId)
            Outcome.Loaded -> { pendingForget(ref.sendId); repliesCame = true }
            Outcome.NotSent -> setSendRow(ref.sendId, ChatError.NotSent(ref))
            Outcome.Unknown -> setSendRow(ref.sendId, ChatError.MaybeSent(ref))
            // stored with no turn: the send is repeated once by the app; when that repeat fails too, the row says the answer did not start
            Outcome.StoredNoTurn -> if (repeated) setSendRow(ref.sendId, ChatError.StoredNoReply(ref)) else repeatOnce(ref)
        }
    }

    /** The sends of this process that were already repeated once ([repeatOnce]): a second repeat of one send is never made. */
    private val repeatedOnce = HashSet<String>()

    /** The sends whose repeat is queued or running (cleared when the repeat's turn ends). */
    private val repeating = HashSet<String>()

    /**
     * The answer of a message stored with no turn started: the same send once more, with its id (the server starts that turn).
     * Once per send: a second call while a repeat is queued or running is left alone (the running one answers); a second call after
     * that repeat ended (its check found no turn again) says so with the row, whose 다시 시도 is the next try (R6-M1). Never dropped.
     */
    private fun repeatOnce(ref: SentRef) {
        if (!repeatedOnce.add(ref.sendId)) {
            if (ref.sendId !in repeating) setSendRow(ref.sendId, ChatError.StoredNoReply(ref))
            return
        }
        repeating += ref.sendId   // queued or running: a second check leaves it alone until the repeat's turn has ended
        host.scope.launch {
            host.state.first { !it.busy }   // the failed reply ends first (its end clears busy)
            start(ref.text, fromComposer = false, tookAttachments = false, answers = ref.answers, secrets = ref.secrets, files = ref.files,
                autoText = ref.autoText, call = ref.call, sendId = ref.sendId, afterId = ref.afterId, repeated = true, bubbleKey = ref.bubble.ifEmpty { null })
        }
    }

    /**
     * 다시 시도 on a message that did not reach the server ([ChatError.NotSent]): the server is asked first with the same id. Sent again
     * with that same id only when the server has no copy and no reply runs; the server then keeps one message. The message keeps what it
     * was sent with (files, answers, the secret guard's choice, the call).
     */
    fun resend(ref: SentRef) {
        val api = runCatching { host.api() }.getOrNull() ?: return
        host.scope.launch {
            // a check of this message that runs now is waited for, not dropped; then the server is asked afresh
            checkOf(ref.sendId).withLock {
                retries.withLock {   // one retry at a time: the next waits until the reply it started has ended
                host.state.first { !it.busy }   // a reply on screen ends first (a retry is never dropped, it runs after it)
                when (settle(api, ref, ref.call)) {
                    Outcome.NotSent -> sendSame(ref)
                    Outcome.StoredNoTurn -> { dropSendRows(ref.sendId); repeatOnce(ref) }

                    Outcome.Loaded, is Outcome.Followed -> {
                        dropSendRows(ref.sendId)
                        pendingForget(ref.sendId)
                        host.scope.launch { runCatching { history.reloadNow(afterReply = true) } }
                    }
                    Outcome.Unknown -> setSendRow(ref.sendId, ChatError.MaybeSent(ref))
                }
                }
            }
        }
    }

    /**
     * 다시 시도 on a stored message whose answer could not start ([ChatError.StoredNoReply]): the same send once more, with its id and as a
     * repeat: no second bubble, and a failure again is the row, never another repeat.
     */
    fun repeatFromRow(ref: SentRef) {
        host.scope.launch {
            checkOf(ref.sendId).withLock {
                retries.withLock {
                    host.state.first { !it.busy }
                    dropSendRows(ref.sendId)
                    start(ref.text, fromComposer = false, tookAttachments = false, answers = ref.answers, secrets = ref.secrets, files = ref.files,
                        autoText = ref.autoText, call = ref.call, sendId = ref.sendId, afterId = ref.afterId, repeated = true, bubbleKey = ref.bubble.ifEmpty { null })
                }
            }
        }
    }

    /**
     * 다시 시도 on a 4xx answer to a send ([ChatError.Message] with its [SentRef]): the same client id again, without a lookup first (a
     * copy the server kept answers "again", so a second message is not possible).
     */
    fun sendAgain(ref: SentRef) {
        host.scope.launch {
            checkOf(ref.sendId).withLock {
                retries.withLock {
                    host.state.first { !it.busy }
                    sendSame(ref)
                }
            }
        }
    }

    /** Sends [ref] again with its own client id, files, answers and choices; the red row (if any) goes first. */
    private suspend fun sendSame(ref: SentRef) {
        dropSendRows(ref.sendId)   // the row goes as the message is sent again; a failure again makes a new row
        if (host.state.value.hasNewer) history.toNewest()
        start(ref.text, fromComposer = false, tookAttachments = false, answers = ref.answers, secrets = ref.secrets, files = ref.files,
            autoText = ref.autoText, call = ref.call, sendId = ref.sendId, afterId = ref.afterId, bubbleKey = ref.bubble.ifEmpty { null })
    }

    /** One check at a time per message (the lock of its id): [recheckMaybeSent], [resend] and [restorePending] settle a message through it. */
    private val checks = HashMap<String, Mutex>()
    private fun checkOf(sendId: String): Mutex = checks.getOrPut(sendId) { Mutex() }

    /** The retries (다시 시도) run one at a time: a second one waits for the reply the first one started to end. */
    private val retries = Mutex()

    /** Sends in this process that have not been answered yet: their own [start] settles them, so a restore leaves them alone. */
    private val inFlight = HashSet<String>()

    /**
     * The rows that may have reached the server are asked again when the app comes back ([ChatError.MaybeSent]). A row whose check is
     * still running is not asked a second time (single-flight, like the news check): the running check settles it.
     */
    fun recheckMaybeSent() {
        val api = runCatching { host.api() }.getOrNull() ?: return
        host.state.value.items.filterIsInstance<ChatItem.Error>().forEach { row ->
            val ref = (row.error as? ChatError.MaybeSent)?.ref ?: return@forEach
            val check = checkOf(ref.sendId)
            if (!check.tryLock()) return@forEach
            host.scope.launch {
                try {
                    when (settle(api, ref, ref.call)) {
                        Outcome.NotSent -> setSendRow(ref.sendId, ChatError.NotSent(ref))
                        Outcome.Loaded -> { dropSendRows(ref.sendId); pendingForget(ref.sendId); host.scope.launch { runCatching { history.reloadNow() } } }
                        is Outcome.Followed -> { dropSendRows(ref.sendId); pendingForget(ref.sendId) }
                        Outcome.StoredNoTurn -> { dropSendRows(ref.sendId); repeatOnce(ref) }
                        Outcome.Unknown -> {}
                    }
                } finally {
                    check.unlock()
                }
            }
        }
    }

    /**
     * The sends kept from the last open process ([pendingKeep]) that show no row now (the app was killed meanwhile): each is checked the
     * same way as a send that failed (the server decides), once the reply on screen has ended.
     */
    private fun restorePending() {
        val api = runCatching { host.api() }.getOrNull() ?: return
        host.sessions.cached(Caches.PENDING).orEmpty()
            .filter { it.sendId !in inFlight && sendRows(it.sendId).isEmpty() }
            .forEach { kept ->
                // a kept send has no bubble on screen in this process: its key (from the last process) is not reused
                val ref = kept.copy(bubble = "")
                val check = checkOf(ref.sendId)
                if (!check.tryLock()) return@forEach
                host.scope.launch {
                    try {
                        host.state.first { !it.busy }
                        when (settle(api, ref, ref.call)) {
                            Outcome.NotSent -> setSendRow(ref.sendId, ChatError.NotSent(ref))
                            Outcome.Unknown -> setSendRow(ref.sendId, ChatError.MaybeSent(ref))
                            Outcome.StoredNoTurn -> repeatOnce(ref)
                            Outcome.Loaded -> { pendingForget(ref.sendId); host.scope.launch { runCatching { history.reloadNow() } } }
                            is Outcome.Followed -> pendingForget(ref.sendId)
                        }
                    } finally {
                        check.unlock()
                    }
                }
            }
    }

    /** The send rows of [sendId] on screen (a send that failed and is not delivered). */
    private fun sendRows(sendId: String): List<ChatItem> = host.state.value.items.filter { sendRefOf(it)?.sendId == sendId }

    private fun dropSendRows(sendId: String) = host.state.update { st -> st.copy(items = st.items.filterNot { sendRefOf(it)?.sendId == sendId }) }

    /** The row of [sendId] becomes [error] (a new row when none is on screen). */
    private fun setSendRow(sendId: String, error: ChatError) {
        if (sendRows(sendId).isEmpty()) {
            host.addError(error)
            return
        }
        host.state.update { st -> st.copy(items = st.items.map { if (it is ChatItem.Error && sendRefOf(it)?.sendId == sendId) ChatItem.Error(it.key, error) else it }) }
    }

    /** The history was cleared on the server: nothing is pending any more. */
    fun forgetAllPending() = host.sessions.keep(Caches.PENDING, emptyList())

    /** A send the app made and has not settled is kept (its text, id and what it carried) until the server has it or is known not to. */
    private fun pendingKeep(ref: SentRef) {
        val now = host.sessions.cached(Caches.PENDING).orEmpty()
        host.sessions.keep(Caches.PENDING, now.filterNot { it.sendId == ref.sendId } + ref)
    }

    private fun pendingForget(sendId: String) {
        val now = host.sessions.cached(Caches.PENDING) ?: return
        val next = now.filterNot { it.sendId == sendId }
        if (next.size != now.size) host.sessions.keep(Caches.PENDING, next)
    }

    /** A failure that may be temporary: no answer, a server error, a timeout or a rate limit (the send may have reached the server). */
    private val ApiError.transient: Boolean get() = isNetwork || status >= 500 || status == 408 || status == 429

    /** The newest stored message in the list (0 when none): a send that may not have arrived is looked for after it. */
    private fun newestStoredId(): Long = host.state.value.items.mapNotNull { (it as? ChatItem.Msg)?.id }.maxOrNull() ?: 0L

    /**
     * 다시 시도 on a reply or an error that is not a message's own failure: a deliberate new ask. A chat reply that runs now is followed
     * instead; otherwise the text is sent as a new message.
     */
    fun retryNew(text: String) {
        val api = runCatching { host.api() }.getOrNull() ?: return
        host.scope.launch {
            host.state.first { !it.busy }   // a reply on screen ends first: the tap runs after it, it is not dropped
            val running = try {
                runningTurns(api)
            } catch (e: CancellationException) {
                throw e
            } catch (_: Exception) {
                return@launch
            }
            val chatTurn = running.firstOrNull { it.source == "chat" }?.turnId?.takeIf { it.isNotEmpty() }
            if (chatTurn != null) followTurn(chatTurn) else send(text)
        }
    }

    /**
     * Picks up the reply this phone started (kept by its id) when the process was killed meanwhile: followed again only while the server
     * still runs it ([AgentStatus.running]); a reply that has ended is not replayed next to its stored message.
     */
    fun reattach() {
        restorePending()
        val kept = host.sessions.cached(Caches.FOLLOWING)?.takeIf { it.isNotEmpty() } ?: return
        if (host.state.value.busy) return
        val api = runCatching { host.api() }.getOrNull() ?: return
        host.scope.launch {
            val ids = try {
                runningTurns(api).map { it.turnId }
            } catch (e: CancellationException) {
                throw e
            } catch (_: Exception) {
                return@launch
            }
            if (kept in ids) followTurn(kept) else host.sessions.keep(Caches.FOLLOWING, "")
        }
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
