package chat.kelo.app.notify

import kotlinx.coroutines.flow.MutableSharedFlow

/**
 * A tapped notification whose target is the chat: the chat then checks for what came in while the app was away ([chatReturns]). Both
 * shells (the phone's MainShell, the desktop's Shell) emit through here, so the rule is tested once.
 */
object ChatReturnRule {
    fun opensChat(target: OpenTarget): Boolean = target == OpenTarget.Chat || target is OpenTarget.ChatAt

    fun emit(target: OpenTarget, chatReturns: MutableSharedFlow<Unit>) {
        if (opensChat(target)) chatReturns.tryEmit(Unit)
    }
}
