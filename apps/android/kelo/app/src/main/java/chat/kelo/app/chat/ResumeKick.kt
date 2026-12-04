package chat.kelo.app.chat

import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleEventObserver
import androidx.lifecycle.LifecycleOwner

/**
 * Calls [onReturn] each time the app comes back to the front while the chat is open: every ON_RESUME after the first one (the first
 * resume after the screen is created is its own start, which loads the chat itself). The view model's "user is back" entry runs from it.
 */
class ResumeKick(private val onReturn: () -> Unit) : LifecycleEventObserver {
    private var firstResumeSeen = false

    override fun onStateChanged(source: LifecycleOwner, event: Lifecycle.Event) {
        if (event != Lifecycle.Event.ON_RESUME) return
        if (firstResumeSeen) onReturn() else firstResumeSeen = true
    }
}
