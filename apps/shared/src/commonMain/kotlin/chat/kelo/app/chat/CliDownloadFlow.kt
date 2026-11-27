package chat.kelo.app.chat

import chat.kelo.app.core.ApiError
import chat.kelo.app.core.KeloApi
import chat.kelo.app.my.CliDownload
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.launch

/**
 * Download, cancel, delete and follow Claude / Antigravity on the Kelo server: ONE flow for every screen that offers it (the model
 * page and the chat's model sheet; iOS mirrors it). Outside any composable, so it is tested on its own.
 *
 * - [onView] gets every new download object (the screen puts it into its provider row); [onEnded] runs when a job's follow or an
 *   action ends (the screen reloads its provider list, and its profile after a delete).
 * - The follow reads GET .../download every [pollMs] (CliDownloadApi.POLL_MS, the brief's 2 s) while the job runs and stops at any
 *   other state, an unknown one too. A read that can succeed later (no connection, 408, 429, 5xx) does not end it: the last view stays
 *   (its Cancel still works), the read's reason is [problem], and the next read goes on. Any other refusal (401, 403, 404) ends the
 *   follow at once: the reason is shown, the box keeps its last state (Cancel still works), and reopening the page follows again.
 *   The screen's scope ends the follow when the screen closes.
 * - [now] is the clock read at each poll: the "N min so far" line is computed from it (CliDownloadRules.elapsedMinutes), so it moves
 *   with the poll that already runs; no timer of its own.
 * - [problem] is the last refusal or failed read in the server's words, with the provider it is about (only that provider's box
 *   shows it); every new action clears it (a retry or a cancel that worked leaves no old line behind).
 */
class CliDownloadFlow(
    private val api: suspend () -> KeloApi,
    private val scope: CoroutineScope,
    private val onView: (name: String, d: CliDownload) -> Unit,
    private val onEnded: suspend () -> Unit,
    private val pollMs: Long = CliDownloadApi.POLL_MS,
    private val clock: () -> Double = { System.currentTimeMillis() / 1000.0 },
) {
    private val _now = MutableStateFlow(clock())
    val now: StateFlow<Double> = _now.asStateFlow()
    private val _problem = MutableStateFlow<Pair<String, String>?>(null)
    val problem: StateFlow<Pair<String, String>?> = _problem.asStateFlow()
    private val following = mutableSetOf<String>()
    private val _work = MutableStateFlow<Pair<String, WorkLook>?>(null)

    /** The running work the confirm lists for a restart: the provider's name and its look. Null until the read has ended. */
    val work: StateFlow<Pair<String, WorkLook>?> = _work.asStateFlow()
    private var askJob: Job? = null

    /**
     * The confirm is about to open for [name] (with its current download object [d]). A download that restarts the server reads the
     * running work first (GET /api/server-update/work?within=...); the confirm waits for that look ([work]). Otherwise the look is
     * NotAsked at once. A newer ask replaces an older read that has not ended.
     */
    fun askFor(name: String, d: CliDownload?) {
        askJob?.cancel()
        _work.value = null
        if (!CliRestartRules.asksWork(d)) {
            _work.value = name to WorkLook.NotAsked
            return
        }
        askJob = scope.launch {
            _work.value = name to try {
                WorkLook.Loaded(api().get<WorkList>(CliRestartRules.workPath(d!!)).items)
            } catch (e: ApiError) {
                WorkLook.Unknown
            }
        }
    }

    /** The screen opened while jobs run (its first provider list): follow each of them. */
    fun followRunning(downloads: Map<String, CliDownload?>) {
        downloads.filterValues { d -> d != null && !CliDownloadRules.finished(d) }.keys
            .forEach { name -> scope.launch { follow(name); onEnded() } }
    }

    /** Follows [name]'s job until it ends; returns at once when it is followed already (that follow sees the end). */
    suspend fun follow(name: String) {
        if (!following.add(name)) return
        try {
            while (true) {
                val d = try {
                    CliDownloadApi(api()).view(name)
                } catch (e: ApiError) {
                    _problem.value = name to e.detail
                    if (!CliDownloadRules.transientRead(e.status)) return   // waiting cannot change this answer: say why, stop here
                    null
                }
                if (d != null) {
                    if (_problem.value?.first == name) _problem.value = null
                    _now.value = clock()
                    onView(name, d)
                    if (CliDownloadRules.finished(d)) return
                }
                delay(pollMs)
            }
        } finally {
            following.remove(name)
        }
    }

    /** The confirm's Yes. A 428 (no consent yet) goes to [onConsent] with the provider's name: the screen asks, then calls start again. */
    fun start(name: String, onConsent: (String) -> Unit) {
        _problem.value = null
        scope.launch {
            try {
                onView(name, CliDownloadApi(api()).start(name))
                follow(name)
            } catch (e: ApiError) {
                val needed = ProviderConsentRules.requiredBy(e)
                if (needed != null) onConsent(needed) else _problem.value = name to e.detail
            } finally {
                onEnded()
            }
        }
    }

    /** Cancel during a download: the server turns this DELETE (never with ?login) into the updater's cancel (202 + the view). */
    fun cancel(name: String) {
        _problem.value = null
        scope.launch {
            try {
                CliDownloadApi(api()).remove(name).download?.let { onView(name, it) }
                follow(name)
            } catch (e: ApiError) {
                _problem.value = name to e.detail
            } finally {
                onEnded()
            }
        }
    }

    /** Delete (the dialog's checkbox is [withLogin]). [mainModel] is the app's sentence for the main-model refusal; [onResult] gets
     *  the answer (fallback / background cleared) before the follow; the removal's own result arrives in the followed view. */
    fun delete(name: String, withLogin: Boolean, mainModel: String, onResult: suspend (CliDeleteResult) -> Unit) {
        _problem.value = null
        scope.launch {
            try {
                val r = CliDownloadApi(api()).remove(name, withLogin = withLogin)
                r.download?.let { onView(name, it) }
                onResult(r)
                follow(name)
            } catch (e: ApiError) {
                _problem.value = name to (if (CliDownloadRules.isMainModel(e.code) || CliDownloadRules.isMainModel(e.detail)) mainModel else e.detail)
            } finally {
                onEnded()
            }
        }
    }

    companion object {
        /** The line of [problem] for [name]'s box ("" for every other box). */
        fun textFor(problem: Pair<String, String>?, name: String): String = problem?.takeIf { it.first == name }?.second.orEmpty()
    }
}
