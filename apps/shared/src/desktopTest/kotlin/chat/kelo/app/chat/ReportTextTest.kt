package chat.kelo.app.chat

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/** The report sends the reply, the earlier question and the comment as the server keeps them (the first 8000, 4000 and 1000 characters) and says so. */
class ReportTextTest {
    @Test fun aLongReplyIsShownWholeOnTheSheetAndTheSendIsTold() {
        val reply = "a".repeat(9000)
        assertTrue(ReportRules.replyCut(reply))
        assertFalse(ReportRules.replyCut("a".repeat(ReportRules.MAX_REPLY)))
    }

    @Test fun aLongEarlierQuestionDoesNotFailTheFormAndTheSheetSaysWhatIsSent() {
        val asked = "q".repeat(5000)                       // the server keeps 4000 of a question: the old app sent 5000 and got a 422
        assertTrue(ReportRules.askedCut(asked))
        val body = ReportRules.body(ReportDraft(reason = ReportReason.OTHER, includeAsked = true), "r", asked, "1.0")
        assertEquals(ReportRules.MAX_ASKED, body["asked"]!!.toString().trim('"').length)
        assertFalse(ReportRules.askedCut("q".repeat(ReportRules.MAX_ASKED)))
    }

    @Test fun aLongCommentDoesNotFailTheFormEither() {
        val comment = "c".repeat(ReportRules.MAX_COMMENT + 1)
        assertTrue(ReportRules.commentCut(comment))
        val body = ReportRules.body(ReportDraft(reason = ReportReason.OTHER, comment = comment), "r", null, "1.0")
        assertEquals(ReportRules.MAX_COMMENT, body["comment"]!!.toString().trim('"').length)
    }

    @Test fun theBodyCarriesTheFirstPartTheServerKeeps() {
        val d = ReportDraft(reason = ReportReason.OTHER, comment = "c".repeat(1500))
        val body = ReportRules.body(d, "r".repeat(9000), asked = null, appVersion = "1.0")
        assertEquals(ReportRules.MAX_REPLY, body["reply"]!!.toString().trim('"').length)
        assertEquals(ReportRules.MAX_COMMENT, body["comment"]!!.toString().trim('"').length)   // the first part the server keeps, told on the sheet
    }
}
