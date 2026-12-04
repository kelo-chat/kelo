package chat.kelo.app.notify

import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.launch
import org.junit.Assert.assertEquals
import org.junit.Test

/** A tapped notification whose target is the chat asks the chat to check for what came in while away (both shells). */
class ChatReturnRuleTest {
    private fun emitted(target: OpenTarget): Int {
        val flow = MutableSharedFlow<Unit>(extraBufferCapacity = 8)
        var n = 0
        val job = CoroutineScope(Dispatchers.Unconfined).launch { flow.collect { n++ } }
        ChatReturnRule.emit(target, flow)
        job.cancel()
        return n
    }

    @Test fun aChatTargetEmitsChatReturns() {
        assertEquals(1, emitted(OpenTarget.Chat))
        assertEquals(1, emitted(OpenTarget.ChatAt(9L)))
    }

    @Test fun otherTargetsDoNot() {
        assertEquals(0, emitted(OpenTarget.Entry("r1")))
        assertEquals(0, emitted(OpenTarget.Task(3L)))
        assertEquals(0, emitted(OpenTarget.Wallet))
    }
}
