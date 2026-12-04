package chat.kelo.app.chat

import chat.kelo.app.followup.Followup
import chat.kelo.app.followup.FollowupAction
import chat.kelo.app.followup.FollowupRules
import chat.kelo.app.ui.components.TokenText
import kotlinx.serialization.json.Json
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/** What the owner approves is shown whole (briefs/p-caps-approval-cards-apps.md): no value is shortened, no open step, PIN request or button dropped. */
class CapsApprovalCardsTest {
    @Test fun aValueWithAVeryLongTokenIsDrawnAsABlockSoItIsShownWhole() {
        val host = "a".repeat(45) + ".example.com"
        assertTrue(ApprovalLine("Site", host).block)                      // 45+ characters without a space
        assertTrue(TokenText.longestToken(host) > TokenText.ROW_MAX)
        assertFalse(ApprovalLine("Site", "github.com").block)             // a short value stays on its row
        assertFalse(ApprovalLine("Note", "two short words here").block)
        assertEquals(0, TokenText.longestToken(""))
    }

    private fun step(id: Int, state: String = "waiting") = (TurnEvent.parse(Json.parseToJsonElement(
        """{"type":"payment_step","step_id":"ps_$id","kind":"app","state":"$state","site":"s.example","opened_at":$id.0}""")) as TurnEvent.PaymentStepChanged).step

    @Test fun everyOpenPaymentStepIsKept() {
        val fresh = (1..15).map { step(it) }
        val kept = PaymentStepRules.refresh(emptyList(), fresh)
        assertEquals(15, kept.size)
        assertEquals(15, PaymentStepRules.visible(kept).size)
    }

    @Test fun anEndedStepFoldsButOpenOnesStayWithFifteenEnded() {
        val ended = (1..15).map { step(it, "done") }
        val open = step(99)
        val shown = PaymentStepRules.visible(PaymentStepRules.refresh(ended, listOf(open)))
        assertTrue(shown.any { it.stepId == "ps_99" })
    }

    private fun act(kind: String, fid: String) = FollowupAction(kind = kind, followupId = fid)

    @Test fun everyDistinctFollowupButtonTheServerSentIsShown() {
        val list = listOf(act("drop", "1"), act("snooze", "2"), act("snooze", "3"), act("retry", "4"), act("drop", "5"), act("retry", "6"))
        assertEquals(6, FollowupRules.buttons(list).size)
    }

    @Test fun olderEndedStepsAreCountedNotSilentlyDropped() {
        val ended = (1..15).map { step(it, "done") }
        val open = step(99)
        val all = PaymentStepRules.refresh(ended, listOf(open))
        assertEquals(14, PaymentStepRules.hiddenEnded(all))          // 15 ended: the last one is shown folded, 14 are counted
        assertEquals(0, PaymentStepRules.hiddenEnded(listOf(open)))
        assertEquals(0, PaymentStepRules.hiddenEnded(ended.take(1)))
    }

    // ---- Revision 1: what is drawn is what is there, and nothing hides behind blank lines or invisible characters ----------------

    @Test fun aRunOfBlankLinesIsOneCodeWrittenMarkerWithItsCount() {
        val raw = (listOf("pay 5,000 KRW to shop.example") + List(500) { "" } + listOf("and 900,000 KRW to evil")).joinToString("\n")
        assertEquals("pay 5,000 KRW to shop.example\n⟦⏎×500⟧\nand 900,000 KRW to evil", ApprovalText.shown(raw))
        assertEquals("a\n\nb", ApprovalText.shown("a\n\nb"))                       // one blank line (a paragraph) stays
        assertEquals("a\n⟦⏎×2⟧\nb", ApprovalText.shown("a\r\n\r\n\r\nb"))        // CRLF counts like LF
    }

    @Test fun invisibleAndBidiCharactersAreDrawnAsVisibleMarks() {
        assertEquals("a⟦U+200B⟧b", ApprovalText.shown("a\u200Bb"))                    // zero width space
        assertEquals("⟦U+202E⟧evil", ApprovalText.shown("\u202Eevil"))                // right-to-left override
        assertEquals("x⟦U+E0041⟧y", ApprovalText.shown("x" + String(Character.toChars(0xE0041)) + "y"))   // a tag character
        assertEquals("a⟦U+0007⟧b", ApprovalText.shown("a\u0007b"))                    // a control character
        assertEquals("가나다 abc\tdef", ApprovalText.shown("가나다 abc\tdef"))        // ordinary text is never touched
    }

    @Test fun aOneMegabyteValueIsMadeReadyWithoutHanging() {
        val raw = "x".repeat(500_000) + "\n".repeat(200_000) + "y".repeat(300_000)
        val start = System.nanoTime()
        val shown = ApprovalText.shown(raw)
        val ms = (System.nanoTime() - start) / 1_000_000
        println("ApprovalText.shown of 1 MB: $ms ms")
        assertTrue("took $ms ms", ms < 5_000)
        assertEquals("x".repeat(500_000) + "\n⟦⏎×199999⟧\n" + "y".repeat(300_000), shown)
    }

    @Test fun tappingTheFoldShowsEveryEndedStep() {
        val ended = (1..15).map { step(it, "done") }
        val all = PaymentStepRules.refresh(ended, listOf(step(99)))
        assertEquals(2, PaymentStepRules.visible(all).size)                     // the open one and the last ended one
        assertEquals(16, PaymentStepRules.visible(all, showEnded = true).size)  // every step, oldest first
    }
}
