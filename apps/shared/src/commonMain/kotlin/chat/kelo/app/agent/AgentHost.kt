package chat.kelo.app.agent

import chat.kelo.app.res.*
import chat.kelo.app.ui.text.*


import org.jetbrains.compose.resources.StringResource
import chat.kelo.app.core.ApiError
import chat.kelo.app.core.KeloApi
import chat.kelo.app.core.Sessions
import kotlin.coroutines.cancellation.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch

/**
 * What the parts of [AgentViewModel] share: its scope, the session, the snackbar messages and the one way a list is loaded
 * ([refresh]: the last good data stays when a load fails).
 */
class AgentHost(val scope: CoroutineScope, private val sessions: Sessions, val platform: chat.kelo.app.chat.ChatPlatform = chat.kelo.app.chat.ChatPlatform.Default) {
    val messages = MutableSharedFlow<AgentMessage>(extraBufferCapacity = 4)

    fun api(): KeloApi = sessions.requireApi()

    fun say(text: StringResource, vararg args: Any) { messages.tryEmit(AgentMessage(text, args.toList())) }

    /** The text the chat shows for the same error (a refused payment Allow, a signature that did not go through). */
    fun sayChatError(e: chat.kelo.app.chat.ChatError) {
        when (e) {
            is chat.kelo.app.chat.ChatError.Localized -> messages.tryEmit(AgentMessage(e.res))
            is chat.kelo.app.chat.ChatError.Message -> messages.tryEmit(AgentMessage(Res.string.agent_error_detail, detail = e.text))
            else -> messages.tryEmit(AgentMessage(Res.string.connect_failed))
        }
    }

    fun sayError(e: Throwable) {
        val detail = (e as? ApiError)?.takeIf { !it.isNetwork }?.detail
        messages.tryEmit(AgentMessage(if (detail != null) Res.string.agent_error_detail else Res.string.connect_failed, detail = detail))
    }

    fun <T> refresh(flow: MutableStateFlow<Loadable<T>>, block: suspend () -> T): kotlinx.coroutines.Job? {
        if (flow.value.loading) return null
        val before = flow.value.data
        flow.update { it.copy(loading = true) }
        return scope.launch {
            try {
                val v = block()
                // the list was changed here while the answer was on its way (a row removed, a switch turned): the answer is older than
                // that change, so it must not cover it; the change's own call asks again
                flow.update { if (it.data != before) it.copy(loading = false) else Loadable(v) }
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                flow.update { it.copy(loading = false, failed = true) }
            }
        }
    }
}
