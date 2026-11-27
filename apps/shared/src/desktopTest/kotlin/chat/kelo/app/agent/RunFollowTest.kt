package chat.kelo.app.agent

import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.test.currentTime
import kotlinx.coroutines.test.runTest
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

/** The task and job pages' reading loop (RunFollow, used by TaskPages.kt / JobPages.kt): on virtual time, no real wait. */
@OptIn(ExperimentalCoroutinesApi::class)
class RunFollowTest {
    @Test
    fun `a finished task page is read again until its worth is judged`() = runTest {
        val answers = ArrayDeque(listOf(
            TaskDetail(id = 7, status = "done", reusablePending = true),
            TaskDetail(id = 7, status = "done", reusablePending = true),
            TaskDetail(id = 7, status = "done", reusable = true),
        ))
        var d: TaskDetail? = null
        var reads = 0
        RunFollow.follow({ reads++; d = answers.removeFirst() }) { RunFollow.taskGoesOn(d) }
        assertEquals(3, reads)
        assertEquals(true, d?.reusable)
        assertEquals(2 * RunFollow.PAUSE_MS, currentTime)
    }

    @Test
    fun `a finished job page is read again until its worth is judged`() = runTest {
        val answers = ArrayDeque(listOf(
            WorkerDetail(id = "w1", status = "done", reusablePending = true),
            WorkerDetail(id = "w1", status = "done", reusable = false),
        ))
        var d: WorkerDetail? = null
        var reads = 0
        RunFollow.follow({ reads++; d = answers.removeFirst() }) { RunFollow.jobGoesOn(d) }
        assertEquals(2, reads)
        assertEquals(RunFollow.PAUSE_MS, currentTime)
    }

    @Test
    fun `a judgment that ended unknown stops the reading and keeps the button`() = runTest {
        var d: TaskDetail? = null
        var reads = 0
        RunFollow.follow({ reads++; d = TaskDetail(id = 7, status = "done", reusable = null, reusablePending = false) }) { RunFollow.taskGoesOn(d) }
        assertEquals(1, reads)
        assertEquals(0L, currentTime)
        assertTrue(SkillRules.canSave(d!!.status, d!!.reusable))
    }

    @Test
    fun `a running job is read until it ends and a failed first read stops`() = runTest {
        val answers = ArrayDeque(listOf(WorkerDetail(id = "w1", status = Worker.RUNNING), WorkerDetail(id = "w1", status = "failed")))
        var d: WorkerDetail? = null
        RunFollow.follow({ d = answers.removeFirst() }) { RunFollow.jobGoesOn(d) }
        assertEquals("failed", d?.status)
        var none: TaskDetail? = null
        var reads = 0
        RunFollow.follow({ reads++ }) { RunFollow.taskGoesOn(none) }   // the first read failed: nothing to follow
        assertEquals(1, reads)
    }
}
