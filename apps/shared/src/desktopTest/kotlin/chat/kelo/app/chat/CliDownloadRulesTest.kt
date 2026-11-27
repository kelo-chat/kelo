package chat.kelo.app.chat

import chat.kelo.app.core.KeloApi
import chat.kelo.app.my.CliDownload
import chat.kelo.app.my.CliStatus
import chat.kelo.app.my.ProviderDetail
import chat.kelo.app.core.ApiError
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class CliDownloadRulesTest {

    @Test
    fun offeredOnlyForAbsentOrFailedWhenItCanBeManaged() {
        assertFalse(CliDownloadRules.offered(null as CliDownload?))
        assertFalse(CliDownloadRules.offered(CliDownload(state = "absent", canManage = false)))
        assertFalse(CliDownloadRules.offered(CliDownload(state = "ready", canManage = true)))
        assertFalse(CliDownloadRules.offered(CliDownload(state = "downloading", canManage = true)))
        assertFalse(CliDownloadRules.offered(CliDownload(state = "removing", canManage = true)))
        assertFalse(CliDownloadRules.offered(CliDownload(state = "unavailable", canManage = true)))
        assertFalse(CliDownloadRules.offered(CliDownload(state = "local", canManage = true)))

        assertTrue(CliDownloadRules.offered(CliDownload(state = "absent", canManage = true)))
        assertTrue(CliDownloadRules.offered(CliDownload(state = "failed", canManage = true)))

        val detailAbsent = ProviderDetail(name = "claude", download = CliDownload(state = "absent", canManage = true))
        assertTrue(CliDownloadRules.offered(detailAbsent))
        val infoAbsent = detailAbsent.asInfo()
        assertTrue(CliDownloadRules.offered(infoAbsent))
    }

    @Test
    fun theDialogShowsOnlyRealNumbers() {
        val none = CliDownload(state = "absent", canManage = true, size = null, took = null)
        assertTrue(CliDownloadRules.lines(none).isEmpty())

        val sizeOnly = CliDownload(state = "absent", canManage = true, size = 2390000000L, took = null)
        val sizeLines = CliDownloadRules.lines(sizeOnly)
        assertEquals(1, sizeLines.size)
        assertEquals(CliDownloadRules.LineKind.Size, sizeLines[0].kind)
        assertEquals(2390000000L, sizeLines[0].bytes)

        val timeOnly = CliDownload(state = "absent", canManage = true, size = null, took = 412.5)
        val timeLines = CliDownloadRules.lines(timeOnly)
        assertEquals(1, timeLines.size)
        assertEquals(CliDownloadRules.LineKind.Time, timeLines[0].kind)
        assertEquals(412.5, timeLines[0].seconds!!, 0.01)

        val both = CliDownload(state = "absent", canManage = true, size = 2390000000L, took = 412.5)
        val bothLines = CliDownloadRules.lines(both)
        assertEquals(2, bothLines.size)
        assertEquals(CliDownloadRules.LineKind.Size, bothLines[0].kind)
        assertEquals(CliDownloadRules.LineKind.Time, bothLines[1].kind)
    }

    @Test
    fun elapsedIsWholeMinutesAtLeastOne() {
        val start = 1000.0
        assertEquals(1, CliDownloadRules.elapsedMinutes(start, 1000.0))
        assertEquals(1, CliDownloadRules.elapsedMinutes(start, 1030.0))
        assertEquals(1, CliDownloadRules.elapsedMinutes(start, 1060.0))
        assertEquals(2, CliDownloadRules.elapsedMinutes(start, 1061.0))
        assertEquals(2, CliDownloadRules.elapsedMinutes(start, 1120.0))
        assertEquals(3, CliDownloadRules.elapsedMinutes(start, 1121.0))
        assertEquals(1, CliDownloadRules.elapsedMinutes(start, 900.0)) // clock before start
    }

    @Test
    fun providersReadTheDownloadStateAndOldServersHaveNone() {
        val oldJson = """{"name":"claude","display_name":"Claude"}"""
        val oldDetail = KeloApi.json.decodeFromString<ProviderDetail>(oldJson)
        assertNull(oldDetail.download)
        val oldInfo = KeloApi.json.decodeFromString<ProviderInfo>(oldJson)
        assertNull(oldInfo.download)

        val newJson = """{
            "name":"claude",
            "display_name":"Claude",
            "download":{
                "state":"absent",
                "can_manage":true,
                "message":"",
                "product":"Claude Code"
            }
        }"""
        val newDetail = KeloApi.json.decodeFromString<ProviderDetail>(newJson)
        assertNotNull(newDetail.download)
        assertEquals("absent", newDetail.download!!.state)
        assertTrue(newDetail.download!!.canManage)
        assertEquals("Claude Code", newDetail.download!!.product)

        val newInfo = KeloApi.json.decodeFromString<ProviderInfo>(newJson)
        assertNotNull(newInfo.download)
        assertEquals("absent", newInfo.download!!.state)
        assertTrue(newInfo.download!!.canManage)
    }

    @Test
    fun deleteQueryAddsLoginOnlyWhenTicked() {
        assertEquals("", CliDownloadRules.deleteQuery(false))
        assertEquals("?login=1", CliDownloadRules.deleteQuery(true))
    }

    @Test
    fun theSignInCheckboxStartsOffEveryTime() {
        assertEquals("", CliDownloadRules.deleteQuery(withLogin = false))
        assertFalse(CliDownloadRules.LOGIN_DEFAULT)                     // the dialog's checkbox starts from this every time
        assertEquals("", CliDownloadRules.deleteQuery(CliDownloadRules.LOGIN_DEFAULT))
    }

    @Test
    fun providersReadTheFinalServerView() {
        // every field the merged server sends (cards 1 and 2); the ones card 3 does not read are ignored
        val json = """{"name":"claude-subscription-directsdk-experimental","download":{"state":"downloading","step":"restarting",
            "can_manage":true,"message":"","error":null,"size":null,"took":null,"started_at":1.5,"product":"Claude Code",
            "restart":true,"cancel_late":false,"login_removed":false,"warning":"the image stays: in use"}}"""
        val d = KeloApi.json.decodeFromString<ProviderDetail>(json).download!!
        assertEquals("downloading", d.state)
        assertEquals("restarting", d.step)
        assertEquals("the image stays: in use", d.warning)
        assertNull(KeloApi.json.decodeFromString<ProviderDetail>("""{"name":"x","download":{"state":"ready"}}""").download!!.warning)
    }

    @Test
    fun aFailedDeleteShowsTheReason() {
        val reason = "Deleting did not finish (the volume is busy)"
        assertEquals(reason, CliDownloadRules.errorShown(CliDownload(state = "ready", error = reason)))
        assertEquals(reason, CliDownloadRules.errorShown(CliDownload(state = "failed", error = reason)))
        assertNull(CliDownloadRules.errorShown(CliDownload(state = "downloading", error = reason)))
        assertNull(CliDownloadRules.errorShown(CliDownload(state = "ready", error = "")))
        assertEquals("the image stays: in use", CliDownloadRules.warningShown(CliDownload(state = "absent", warning = "the image stays: in use")))
        assertNull(CliDownloadRules.warningShown(CliDownload(state = "absent")))
        assertNull(CliDownloadRules.warningShown(CliDownload(state = "removing", warning = "x")))
    }

    @Test
    fun anUnknownStepShowsTheFirstStepText() {
        // a step this app does not know (a newer server) shows the first step's text; "restarting" has its own text (CliRestartRulesTest)
        assertEquals(CliDownloadRules.stepResource("preparing"), CliDownloadRules.stepResource("somethingNewFromTheServer"))
    }

    @Test
    fun aSidecarThatDoesNotAnswerShowsItsHintAlone() {
        val hint = "Not answering on your Kelo server right now."
        assertTrue(CliDownloadRules.hintOnly(CliStatus(installed = false, remote = true, hint = hint)))
        assertFalse(CliDownloadRules.hintOnly(CliStatus(installed = false, remote = true, hint = "")))
        assertFalse(CliDownloadRules.hintOnly(CliStatus(installed = false, remote = false, hint = hint)))
        assertFalse(CliDownloadRules.hintOnly(CliStatus(installed = true, remote = true, hint = hint)))
    }

    @Test
    fun everyPickerAsksOncePerProviderPick() {
        val absent = ProviderInfo(name = "claude-subscription-directsdk-experimental", download = CliDownload(state = "absent", canManage = true))
        assertTrue(CliDownloadRules.askOnPick("anthropic", absent.name, absent))       // main, fallback and background alike
        assertFalse(CliDownloadRules.askOnPick(absent.name, absent.name, absent))      // a model change inside the same provider
        assertFalse(CliDownloadRules.askOnPick("", absent.name, absent.copy(download = CliDownload(state = "ready", canManage = true))))
        assertFalse(CliDownloadRules.askOnPick("", absent.name, absent.copy(download = CliDownload(state = "absent", canManage = false))))
    }

    @Test
    fun theNotReadyLineIsNotShownWhereADownloadBoxIs() {
        assertFalse(CliDownloadRules.notReadyLine(ProviderInfo(name = "c", configured = false, download = CliDownload(state = "absent"))))
        assertTrue(CliDownloadRules.notReadyLine(ProviderInfo(name = "openrouter", configured = false)))
        assertFalse(CliDownloadRules.notReadyLine(ProviderInfo(name = "openrouter", configured = true)))
    }

    @Test
    fun aFailedDownloadWithoutAReasonGetsTheAppsOwnLine() {
        assertNull(CliDownloadRules.failedText(CliDownload(state = "failed")))        // the box then says cli_download_failed
        assertEquals("The download did not finish (x)", CliDownloadRules.failedText(CliDownload(state = "failed", error = "The download did not finish (x)")))
    }

    @Test
    fun anUnknownStateEndsTheFollowAndIsDrawnWithTheServersMessage() {
        val d = CliDownload(state = "checking", message = "Checking…")
        assertTrue(CliDownloadRules.finished(d))
        assertFalse(d.state in CliDownloadRules.KNOWN)
        assertFalse(CliDownloadRules.offered(d))
    }

    @Test
    fun aLateCancelIsSaidOnlyWhileReady() {
        assertTrue(CliDownloadRules.lateCancelShown(CliDownload(state = "ready", cancelLate = true)))
        assertFalse(CliDownloadRules.lateCancelShown(CliDownload(state = "absent", cancelLate = true)))
        assertFalse(CliDownloadRules.lateCancelShown(CliDownload(state = "ready")))
    }

    @Test
    fun theRemovalResultIsReadInsideTheView() {
        val r = KeloApi.json.decodeFromString<CliDeleteResult>(
            """{"ok":true,"fallback_cleared":false,"background_cleared":true,"download":{"state":"removing","restart":true,"cancel_late":false,"login_removed":true,"warning":"w"}}""")
        assertTrue(r.backgroundCleared)
        assertTrue(r.download!!.loginRemoved)
        assertTrue(r.download!!.restart)
        assertEquals("w", r.download!!.warning)
    }

    @Test
    fun aCliThatIsAlreadyBoxedAboveIsNotBoxedAgain() {
        // one box per CLI across main, fallback and background: the first picker that shows a CLI keeps its box
        assertFalse(CliDownloadRules.pickedBoxShown(listOf("claude"), "claude"))           // fallback = main
        assertTrue(CliDownloadRules.pickedBoxShown(listOf("claude"), "agy"))                // fallback = another CLI
        assertFalse(CliDownloadRules.pickedBoxShown(listOf("claude", "agy"), "agy"))        // background = the fallback's CLI
        assertTrue(CliDownloadRules.pickedBoxShown(listOf("claude", "agy"), "other"))       // background = a provider with no CLI box
    }

    @Test
    fun noStartedAtMeansNoElapsedLineAtAll() {
        // the server sends 0.0 when the updater gave no start: never a number of minutes measured from 1970
        assertNull(CliDownloadRules.elapsedMinutes(null, 1000.0))
        assertNull(CliDownloadRules.elapsedMinutes(0.0, 1000.0))
        assertNull(CliDownloadRules.elapsedMinutes(-5.0, 1000.0))
        assertNull(CliDownloadRules.elapsedMinutes(Double.NaN, 1000.0))
        assertEquals(1, CliDownloadRules.elapsedMinutes(1000.0, 1000.0))
    }

    @Test
    fun onlyAReadThatCanSucceedLaterKeepsTheFollowGoing() {
        assertTrue(CliDownloadRules.transientRead(ApiError.NO_RESPONSE))   // no connection
        assertTrue(CliDownloadRules.transientRead(408))
        assertTrue(CliDownloadRules.transientRead(429))
        assertTrue(CliDownloadRules.transientRead(500))                    // the server is restarting
        assertTrue(CliDownloadRules.transientRead(503))
        assertFalse(CliDownloadRules.transientRead(401))
        assertFalse(CliDownloadRules.transientRead(403))
        assertFalse(CliDownloadRules.transientRead(404))
        assertFalse(CliDownloadRules.transientRead(400))
    }
}
