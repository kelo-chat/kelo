package chat.kelo.app.approval

import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import chat.kelo.app.LocalAppServices
import chat.kelo.app.ui.components.ErrorText
import chat.kelo.app.ui.text.string

/**
 * The one line that says this phone's payment approval key could not be registered with the server it talks to (a payment would then be
 * refused), drawn on the Devices page under this phone and on an open payment card above Allow / Deny. Nothing for a server that is too old
 * to know approval keys, for a registered key, or on desktop (no key is made there). Allow stays enabled: the server decides.
 */
@Composable
fun ApprovalKeyLine() {
    val api by LocalAppServices.current.sessions.api.collectAsStateWithLifecycle()
    val states by ApprovalKeyRegistrar.states.collectAsStateWithLifecycle()
    val line = ApprovalKeyNotice.line(api?.baseUrl?.let { states[ApprovalKeyRegistrar.serverKey(it)] } ?: ApprovalKeyState.UNKNOWN) ?: return
    ErrorText(string(line), small = true)
}
