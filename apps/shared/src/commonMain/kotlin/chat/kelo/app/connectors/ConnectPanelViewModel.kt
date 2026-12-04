package chat.kelo.app.connectors

import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import chat.kelo.app.core.ApiError
import chat.kelo.app.core.Sessions
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch

/** What a connect form says when something did not work: the server's own words, or one of the app's. */
sealed interface ConnectError {
    data class Said(val text: String) : ConnectError

    /** No browser opened the service's own page. */
    data object NoBrowser : ConnectError

    /** The chosen key file could not be read. */
    data object FileUnreadable : ConnectError

    /** The chosen key file is too large to be a key file: its size in whole kilobytes (rounded up). */
    data class FileTooLarge(val kb: Int) : ConnectError
}

/** The server's words for [this]. */
internal fun ApiError.said(): ConnectError = ConnectError.Said(detail)

/** Removes the stored connection [item]; a failure is ignored (the reload that follows shows what is still connected). [name]: what the
 *  forget question calls it (the panel's service name); "" = looked up in the connector list. */
internal suspend fun Sessions.disconnectQuietly(item: String, name: String = "") {
    val data = runCatching { ConnectorCalls.disconnect(requireApi(), item) }.getOrNull() ?: return
    askToForget(item, data, fallbackName = item, name = name)   // the dialog (ForgetDataHost) asks whether to forget what it left
}

/** [looked]: the connector found by its id, for a panel that was not handed one (the chat's connect card). [missing]: the server's list
 * came back without this id. [failed]: the list could not be read. Either one is said in one line instead of waiting. */
data class ConnectPanelState(val looked: Connector? = null, val missing: Boolean = false, val failed: Boolean = false)

/** Looks a connector up by id when the panel is shown without one: GET /api/connectors, again whenever something changed. */
class ConnectPanelViewModel(private val sessions: Sessions, private val id: String) : ViewModel() {
    private val _state = MutableStateFlow(ConnectPanelState())
    val state: StateFlow<ConnectPanelState> = _state.asStateFlow()

    fun lookUp() {
        viewModelScope.launch {
            runCatching { ConnectorCalls.list(sessions.requireApi()) }
                .onSuccess { l -> val c = l.find { it.id == id }; _state.update { it.copy(looked = c, missing = c == null, failed = false) } }
                .onFailure { _state.update { it.copy(failed = true) } }
        }
    }
}
