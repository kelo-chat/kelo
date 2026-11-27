package chat.kelo.app.agent

import kotlinx.coroutines.delay

/** How a chat task's or background job's page follows its run (TaskPages.kt, JobPages.kt): read it, and read it again after
 *  [PAUSE_MS] while there is more to see: the run is still going, or Kelo is still judging whether it is worth a skill
 *  (SkillRules.awaitsJudgment). A judgment that ended, with a verdict or without one, ends the reading. */
object RunFollow {
    /** The pages' existing reading cadence (it was inline in both pages). */
    const val PAUSE_MS: Long = 3_000

    fun taskGoesOn(d: TaskDetail?): Boolean =
        d?.running == true || SkillRules.awaitsJudgment(d?.status.orEmpty(), d?.reusablePending == true)

    fun jobGoesOn(d: WorkerDetail?): Boolean =
        d?.status == Worker.RUNNING || SkillRules.awaitsJudgment(d?.status.orEmpty(), d?.reusablePending == true)

    /** Calls [read] (it keeps what it read, or marks the failure) until [goesOn] says there is nothing more to wait for. */
    suspend fun follow(read: suspend () -> Unit, goesOn: () -> Boolean) {
        while (true) {
            read()
            if (!goesOn()) break
            delay(PAUSE_MS)
        }
    }
}
