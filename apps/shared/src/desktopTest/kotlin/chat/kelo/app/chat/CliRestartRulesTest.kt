package chat.kelo.app.chat

import chat.kelo.app.my.CliDownload
import chat.kelo.app.res.*
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/** The first download's restart notice and work list (brief restart-a, X-2): pure rules only. */
class CliRestartRulesTest {

    @Test fun aRestartReadsTheWorkWithTheMeasuredWindow() {
        assertEquals(412, CliRestartRules.window(CliDownload(state = "absent", restart = true, took = 412.5)))
        assertEquals("/api/server-update/work?within=412", CliRestartRules.workPath(CliDownload(took = 412.5)))
    }

    @Test fun noMeasureMeansWithinZero() {
        assertEquals(0, CliRestartRules.window(CliDownload(restart = true, took = null)))
        assertEquals("/api/server-update/work?within=0", CliRestartRules.workPath(CliDownload(took = null)))
    }

    @Test fun workLinesShowKindNameStateAndTheRunThatAsked() {
        val approval = WorkItem(kind = "approval", name = "Summary", state = "waiting_owner", at = 1000.0, of = "Morning run")
        assertEquals(
            "Approval card · Summary (Morning run) · waiting for you since 10:00",
            CliRestartRules.line("Approval card", approval, "waiting for you since 10:00"),
        )
        val chat = WorkItem(kind = "chat", name = "", state = "running", at = 1000.0, of = "Morning run")
        assertEquals("Chat reply · running since 10:00", CliRestartRules.line("Chat reply", chat, "running since 10:00"))
        val job = WorkItem(kind = "job", name = "Backup", state = "running", of = "ignored")
        assertEquals("Background job · Backup", CliRestartRules.line("Background job", job, null))
    }

    @Test fun unknownKindsAndStatesAreLeftOut() {
        assertNull(CliRestartRules.kindWord("mystery"))
        assertNull(CliRestartRules.stateWord("paused"))
        assertEquals(Res.string.cli_download_work_chat, CliRestartRules.kindWord("chat"))
        assertEquals(Res.string.cli_download_work_starts, CliRestartRules.stateWord("starts"))
        // an unknown kind: its name and state only
        assertEquals("Summary · running since 10:00", CliRestartRules.line(null, WorkItem(kind = "mystery", name = "Summary", state = "running"), "running since 10:00"))
    }

    @Test fun theButtonSaysAnywayOnlyWithWork() {
        assertTrue(CliRestartRules.anyway(WorkLook.Unknown))
        assertTrue(CliRestartRules.anyway(WorkLook.Loaded(listOf(WorkItem(kind = "chat", name = "x", state = "running")))))
        assertFalse(CliRestartRules.anyway(WorkLook.Loaded(emptyList())))
        assertFalse(CliRestartRules.anyway(WorkLook.NotAsked))
    }

    @Test fun theRestartingStepHasItsTextAndNoCancel() {
        assertEquals(Res.string.cli_download_step_restarting, CliDownloadRules.stepResource("restarting"))
        assertFalse(CliDownloadRules.cancelShown(CliDownload(state = "downloading", step = "restarting")))
        assertTrue(CliDownloadRules.cancelShown(CliDownload(state = "downloading", step = "building")))
    }

    @Test fun noWorkLookNoRestartNeedsNoWork() {
        assertFalse(CliRestartRules.asksWork(CliDownload(restart = false)))
        assertFalse(CliRestartRules.asksWork(null))
        assertTrue(CliRestartRules.asksWork(CliDownload(restart = true)))
    }
}
