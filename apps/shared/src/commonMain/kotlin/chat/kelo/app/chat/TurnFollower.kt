package chat.kelo.app.chat

import chat.kelo.app.core.ApiError
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitCancellation
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeoutOrNull
import kotlin.coroutines.cancellation.CancellationException

/** Where the follower reports that the line to the server is down, and back. Called once per change, not per attempt. */
interface FollowLine {
    fun down() {}
    fun up() {}
    object None : FollowLine
}

/** How a follow ended: the reply is over ([Done]), or it ended while the phone was away and its result is stored ([EndedAway]). */
sealed interface FollowEnd {
    data object Done : FollowEnd
    data object EndedAway : FollowEnd
}

/**
 * Web api.ts talk(): start a reply, then follow it with short requests instead of one long stream. A request that fails for a
 * passing reason (no signal, a gateway hiccup) is made again from the same place, for as long as the reply is followed, so nothing
 * is lost and the reply keeps running on the server meanwhile. Returns when the reply is over.
 *
 * Cancelling the calling coroutine is the Stop button (or leaving the screen): the server is told to stop with DELETE /api/turns/{id}.
 *
 * [visible] says whether the app is on screen. Breaks while it is not do not count toward giving up on sockets, and a socket
 * that has been silent for longer than [STALE_ON_WAKE_MS] is reopened at once when [wake] fires (the app came back).
 */
class TurnFollower(
    private val api: TurnApi,
    private val clock: () -> Long = { System.currentTimeMillis() },
    private val visible: () -> Boolean = { true },
    private val wake: suspend () -> Unit = { awaitCancellation() },
    private val sleep: suspend (Long) -> Unit = { delay(it) },   // last: callers pass it as the trailing lambda
) {
    suspend fun talk(
        text: String, timezone: String, answers: List<ReplyAnswer> = emptyList(), secrets: String? = null,
        attachments: List<String> = emptyList(), autoText: Boolean = false, call: String? = null,
        line: FollowLine = FollowLine.None, onId: (String) -> Unit = {}, clientMessageId: String? = null,
        onEvent: (TurnEvent) -> Unit,
    ): FollowEnd {
        val id = api.start(text, timezone, answers, secrets, attachments, autoText, call, clientMessageId)
        onId(id)
        // an empty id: the server already stored this message and its reply is over ("again"), so nothing is followed here
        if (id.isEmpty()) return FollowEnd.EndedAway
        return follow(id, line, onEvent)
    }

    /**
     * Follows the reply [id] until it is over: one started here, or one the server started for this phone (a secure entry saved).
     * Over its WebSocket first (opened again from the last event after a break); where sockets do not get through, with the
     * long-poll for a while ([SocketGate]).
     */
    suspend fun follow(id: String, line: FollowLine = FollowLine.None, onEvent: (TurnEvent) -> Unit): FollowEnd {
        val lines = LineState(line)
        var after = 0
        var broke = false   // had a break: the phone was away or the line dropped, so a 404 now means the reply ended meanwhile
        try {
            if (SocketGate.open(clock())) {
                var tries = 0          // breaks in a row without progress, counted only while the app is on screen
                var breaksInRow = 0    // for the backoff: every break without progress, on screen or not
                while (tries < SOCKET_TRIES) {
                    val before = after
                    val end = socketOnce(id, after, lines) { seq, ev ->
                        if (seq == after) { onEvent(ev); after++ } else if (seq > after) throw SocketGap()
                    }
                    if (lines.takeReopen()) continue   // a stale socket reopened at the app's return: not a try, no backoff
                    when (end) {
                        is SocketEnd.Done -> { lines.up(); return FollowEnd.Done }
                        SocketEnd.Gone -> {
                            if (broke || after > 0) return FollowEnd.EndedAway
                            throw ApiError(404, "that reply is gone (it was stopped, or finished a while ago)")
                        }
                        SocketEnd.Unavailable -> break
                        SocketEnd.Broken -> {
                            broke = true
                            lines.down()
                            breaksInRow = if (after > before) 1 else breaksInRow + 1
                            if (visible()) tries = if (after > before) 1 else tries + 1   // progress resets the count
                            pause(breaksInRow)
                        }
                    }
                }
                if (tries >= SOCKET_TRIES) SocketGate.block(clock())   // sockets do not get through here: poll for a while
            }
            return pollFrom(id, after, lines, broke) { ev -> onEvent(ev); after++ }
        } catch (e: CancellationException) {
            withContext(NonCancellable) {
                withTimeoutOrNull(STOP_TIMEOUT_MS) { runCatching { api.stop(id) } }
            }
            throw e
        }
    }

    /** One socket attempt. A socket silent for [STALE_ON_WAKE_MS] when the app wakes is cut and reported as a reopen, not a break. */
    private suspend fun socketOnce(id: String, after: Int, lines: LineState, onEvent: (Int, TurnEvent) -> Unit): SocketEnd = coroutineScope {
        val sock = async {
            try {
                api.socket(id, after, { lines.alive() }) { seq, ev -> lines.alive(); onEvent(seq, ev) }
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                SocketEnd.Broken
            }
        }
        val watch = launch {
            while (true) {
                wake()
                if (clock() - lines.lastAlive > STALE_ON_WAKE_MS) { lines.reopen = true; lines.lastAlive = clock(); sock.cancel(); return@launch }
            }
        }
        try {
            sock.await()
        } catch (e: CancellationException) {
            if (!lines.reopen) throw e
            SocketEnd.Broken
        } finally {
            watch.cancel()
        }
    }

    /**
     * Runs [block] unless the app comes back to a line that has been silent for [STALE_ON_WAKE_MS]: then it is cut (null) and
     * the caller asks again from the same place, which is not a try. Other failures are thrown as they are.
     */
    private suspend fun <T> untilWake(lines: LineState, block: suspend () -> T): T? = coroutineScope {
        var cut = false
        val req = async { block() }
        val watch = launch {
            while (true) {
                wake()
                if (clock() - lines.lastAlive > STALE_ON_WAKE_MS) { cut = true; lines.lastAlive = clock(); req.cancel(); return@launch }
            }
        }
        try {
            req.await()
        } catch (e: CancellationException) {
            if (!cut) throw e
            null
        } finally {
            watch.cancel()
        }
    }

    /**
     * Waits before the next try after a failed one. On screen: the growing [backoff]. Away: no try at all until the next wake (the
     * return), so a app that is not watched costs no requests.
     */
    private suspend fun pause(failures: Int) {
        if (visible()) sleep(backoff(failures)) else wake()
    }

    private suspend fun pollFrom(id: String, from: Int, lines: LineState, broke0: Boolean, onEvent: (TurnEvent) -> Unit): FollowEnd {
        var after = from
        var broke = broke0
        var failures = 0
        while (true) {
            val r = try {
                untilWake(lines) { api.poll(id, after) } ?: continue   // cut at the return: asked again, no try counted
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                if (e is ApiError && !e.isTransient) {
                    if (e.status == 404 && (broke || after > 0)) return FollowEnd.EndedAway
                    throw e
                }
                broke = true
                lines.down()
                failures += 1
                pause(failures)
                continue
            }
            failures = 0
            lines.alive()
            r.events.forEach(onEvent)
            after = r.next
            if (r.done) return FollowEnd.Done
        }
    }

    /** The line state: down at the first failed attempt of a series, up at the first sign of life after it. */
    private inner class LineState(private val line: FollowLine) {
        private var isDown = false
        var lastAlive = clock()
        var reopen = false
        fun down() { if (!isDown) { isDown = true; line.down() } }
        fun up() { if (isDown) { isDown = false; line.up() } }
        fun alive() { lastAlive = clock(); up() }
        /** True once after a stale socket was cut at a wake. */
        fun takeReopen(): Boolean { val r = reopen; reopen = false; return r }
    }

    private class SocketGap : Exception()

    companion object {
        /** Socket attempts in a row without a new event before the follower polls instead. */
        const val SOCKET_TRIES = 3
        /** A socket with no sign of life for this long is reopened when the app comes back (more than one server ping interval). */
        // OPEN: not owner-decided (30 s comes from the brief, not from the owner); the value stays until the owner decides
        const val STALE_ON_WAKE_MS = 30_000L
        private const val STOP_TIMEOUT_MS = 10_000L

        /** Anything that is not an answer from the server (a broken line, an unreadable body) counts as passing. */
        fun isTransient(e: Throwable): Boolean = e !is ApiError || e.isTransient

        /** 0.5, 1, 2, 4, 8, 16, 32 s, then the silence limit: the wait grows while the app is on screen. */
        // OPEN: the cap is KeloTurnSilence.MS (60 s), not owner-decided; the backoff steps stay until the owner decides
        fun backoff(failures: Int): Long = minOf(500L shl (failures - 1).coerceIn(0, 7), KeloTurnSilence.MS)
    }
}

/** The server pings a socket every 25 s; a socket silent for longer than [MS] is broken (no message for more than two pings). */
object KeloTurnSilence {
    // OPEN: not owner-decided (the 60 s silence limit and the backoff cap that uses it); the value stays until the owner decides
    const val MS = 60_000L
}

object SocketWatch {
    fun isSilent(lastAt: Long, now: Long): Boolean = now - lastAt > KeloTurnSilence.MS
}

/**
 * When the "connection is unstable" line shows: the line has been down for [NOTICE_AFTER_MS] while the app is on screen.
 * It is never a chat row; it is a status line while the answer keeps being made on the server.
 */
object ReconnectRules {
    /** owner decision 2026-11-29 (item 34): how long the line must be down, on screen, before the line shows. */
    const val NOTICE_AFTER_MS = 15_000L

    fun showLine(watchedDownMs: Long): Boolean = watchedDownMs >= NOTICE_AFTER_MS
}

/**
 * How long the line has been down while the app is on screen. Counted per tick; the count restarts at every return, and the tick
 * that comes back counts nothing, so the time away is never counted.
 */
class LineDownTimer {
    private var watched = 0L
    private var lastVisible = false

    /** [elapsedMs] since the previous tick; true when the line shows now. */
    fun tick(elapsedMs: Long, down: Boolean, visible: Boolean): Boolean {
        watched = if (down && visible && lastVisible) watched + elapsedMs else 0L
        lastVisible = visible
        return ReconnectRules.showLine(watched)
    }
}

/** Whether sockets are tried at all: one per app process. After a route refused them, they are skipped for [BLOCK_MS]. */
object SocketGate {
    const val BLOCK_MS = 10 * 60_000L
    @Volatile private var until = 0L
    fun open(now: Long): Boolean = now >= until
    fun block(now: Long) { until = now + BLOCK_MS }
    internal fun reset() { until = 0L }
}
