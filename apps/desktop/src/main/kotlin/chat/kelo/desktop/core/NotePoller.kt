package chat.kelo.desktop.core

import chat.kelo.app.res.*
import chat.kelo.app.ui.text.loadString
import org.jetbrains.compose.resources.StringResource
import chat.kelo.app.agent.NotificationPage
import chat.kelo.app.agent.ServerNotification
import chat.kelo.app.agent.SettledItems
import chat.kelo.app.notify.ItemIds
import chat.kelo.app.core.ApiError
import chat.kelo.app.core.KeloApi
import chat.kelo.app.notify.NotePolling
import chat.kelo.app.notify.NoteTypes
import chat.kelo.app.notify.NotifyRules
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlin.coroutines.coroutineContext

/**
 * The desktop's notifications from the server: what the phone gets as a push (a finished scheduled run, an approval waiting, a
 * message the agent sent by itself under "Kelo가 먼저 알려주기"), asked for every [PERIOD_MS] while Kelo runs, also from the tray.
 * GET /api/notifications?after=<last>&order=asc: the first check only notes where the list stands (old ones are not replayed); later ones
 * show what nobody has seen, but not while the window is in front (the app itself shows it then).
 */
class NotePoller(
    private val settings: Settings,
    private val shown: () -> Boolean,
    /** The waiting items whose notes are up, and what to do with the ones the server says are settled (AppContainer.shelf / settleItems) */
    private val shownItems: () -> Collection<String> = { emptyList() },
    private val settle: (List<String>) -> Unit = {},
    private val post: suspend (ServerNotification) -> Unit,
) {
    private val lock = Mutex()

    suspend fun check(api: KeloApi) = lock.withLock {
        val last = settings.lastNote(api.baseUrl)
        val cursor = if (last == null) {
            val page = api.get<NotificationPage>("/api/notifications?after=0&limit=${NotePolling.PAGE_SIZE}")
            NotifyRules.nextCursor(0, page.items)
        } else {
            NotePolling.fetchAll(api, last, onCursor = { settings.setLastNote(api.baseUrl, it) }) { items ->
                NotifyRules.fresh(items, last).forEach { n ->
                    if (NotifyRules.shouldPost(foreground = shown(), seen = n.seen, alreadyPosted = n.id <= last)) post(n)
                }
            }
        }
        settings.setLastNote(api.baseUrl, cursor)
        dropSettled(api)
    }

    /** The notes of waiting items that were answered elsewhere, ran out or were cancelled leave the shelf (same ask as the phones). */
    suspend fun dropSettled(api: KeloApi) {
        for (path in ItemIds.settledPaths(shownItems())) {
            val gone = try { api.get<SettledItems>(path).ids } catch (e: CancellationException) { throw e } catch (e: Exception) { return }
            settle(gone)
        }
    }

    /** Runs until cancelled; [api] is read each round (signing out stops the checks, signing in starts them again). */
    suspend fun loop(api: () -> KeloApi?) {
        while (coroutineContext.isActive) {
            val a = api()
            if (a != null) {
                try {
                    check(a)
                } catch (e: CancellationException) {
                    throw e
                } catch (e: ApiError) {
                    // offline or signed out: the next round tries again
                } catch (e: Exception) {
                }
            }
            delay(PERIOD_MS)
        }
    }

    companion object {
        const val PERIOD_MS = 30_000L

        /** Whether a notification type is a warning (an approval waiting, something paused) rather than news. */
        fun isWarning(n: ServerNotification): Boolean = n.urgent || n.type == NoteTypes.APPROVAL_WAITING || n.type == NoteTypes.SCHEDULE_DISABLED ||
            n.type == NoteTypes.SCHEDULE_PAUSED || n.type == NoteTypes.WATCH_DISABLED
    }
}

/** A server notification in the app's own words, exactly as the phone's Notifier.post (apps/android/kelo .../notify/Notifier.kt). */
object NoteText {
    fun titleRes(type: String, urgent: Boolean = false): StringResource = when (type) {
        NoteTypes.TASK_DONE -> Res.string.notify_task_done
        NoteTypes.TASK_FAILED -> Res.string.notify_task_failed
        NoteTypes.APPROVAL_WAITING -> if (urgent) Res.string.notify_approval_urgent else Res.string.notify_approval_waiting
        NoteTypes.PAYMENT_AUTO -> Res.string.notify_payment_auto
        NoteTypes.SCHEDULE_PAUSED -> Res.string.notify_schedule_paused
        NoteTypes.WATCH_FIRED -> Res.string.notify_watch_fired
        NoteTypes.WATCH_DISABLED -> Res.string.notify_watch_disabled
        NoteTypes.PROACTIVE -> Res.string.notify_proactive
        NoteTypes.BETA_REQUEST -> Res.string.notify_beta_request
        NoteTypes.CLI_UPDATE -> Res.string.notify_cli_update
        NoteTypes.SERVER_UPDATE -> Res.string.server_update_notify
        NoteTypes.STORAGE -> Res.string.storage_notify
        NoteTypes.BRIEFING -> Res.string.notify_briefing
        else -> Res.string.notify_schedule_disabled
    }

    /** (title, body): a watcher's and the agent's own notes carry their own title; an empty body says to open the app. */
    suspend fun of(n: ServerNotification): Pair<String, String> {
        val title = NotifyRules.titleOf(n, loadString(titleRes(n.type, n.urgent)), loadString(Res.string.notify_open_hint))
        val body = n.body.ifBlank { n.title }.ifBlank { loadString(Res.string.notify_open_hint) }
        return title to body
    }
}
