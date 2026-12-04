package chat.kelo.app.notify

import chat.kelo.app.agent.ServerNotification
import kotlin.test.Test
import kotlin.test.assertEquals

class NotifyTargetTest {
    @Test fun aChatRepliesDoneOrFailedNotificationOpensTheChat() {
        assertEquals(OpenTarget.Chat, NotifyRules.target(ServerNotification(id = 1, type = "task_done", taskId = 3, taskSource = "chat")))
        assertEquals(OpenTarget.Chat, NotifyRules.target(ServerNotification(id = 2, type = "task_failed", taskId = 4, taskSource = "chat")))
    }

    @Test fun aTaskOfAnotherSourceOrAnOlderServerStillOpensTheWorkPage() {
        assertEquals(OpenTarget.Task(3), NotifyRules.target(ServerNotification(id = 1, type = "task_done", taskId = 3, taskSource = "schedule:9")))
        assertEquals(OpenTarget.Task(3), NotifyRules.target(ServerNotification(id = 2, type = "task_done", taskId = 3)))
        assertEquals(OpenTarget.Chat, NotifyRules.target(ServerNotification(id = 3, type = "task_done", taskId = null)))
    }
}
