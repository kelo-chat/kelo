package chat.kelo.app.chat

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File

/**
 * Every text of an approval, payment, preapproval, permission or answer card that came from outside goes through ApprovalValueText
 * (briefs/p-approval-shown-rule.md section 6). This scans EVERY Kotlin file of the card folders (chat/ and agent/) whose name says it is a card
 * part (CARD_WORDS), so a new card file is scanned by default; a file that is not such a card is listed in NOT_CARDS with the reason. In a
 * scanned file a bare Text( / MutedText( / ErrorText( whose first argument is not one of the app's own fixed strings must be listed in ALLOWED
 * EXACTLY (file, the whole first argument) with the reason it is not an outside text. Nothing is allowed by prefix.
 */
class ApprovalCardsComponentScanTest {
    private val cardWords = Regex("(Card|Approval|Payment|Purchase|Grant|Recipient|Reply|Ask|Shipping|Login|Order|Preapproval|Location|Consent|Secret|Work)")

    /** Files whose name matches but that are not an approval, payment, permission or answer card: why. */
    private val notCards = mapOf(
        "chat/ApprovalText.kt" to "the rule and its component themselves",
        "chat/ApprovalTextTable.kt" to "generated data",
        "chat/BriefingCard.kt" to "the morning briefing: read-only, nothing is approved or answered on it",
        "chat/CallCardRow.kt" to "a row of the call history: read-only",
        "chat/CallCards.kt" to "the call history cards: read-only",
        "chat/ChatCardActions.kt" to "no drawing: the actions of the cards",
        "chat/ChatConsent.kt" to "no drawing: consent state",
        "chat/ChatSecrets.kt" to "no drawing: key-entry state",
        "chat/ConnectCard.kt" to "the connect-an-app card: its app names are the app's own list",
        "chat/QuickReplyRules.kt" to "no drawing: rules",
        "chat/SecretGuard.kt" to "no drawing: rules",
        "chat/VaultCardRow.kt" to "a row of the saved cards list in settings: the owner's own card nicknames, nothing to approve",
        "chat/ReplyFields.kt" to "no drawing: rules of the typed answers",
        "chat/ReplyLive.kt" to "no drawing: state",
        "chat/ChatAsks.kt" to "no drawing: rules",
        "chat/PaymentStepCalls.kt" to "no drawing: calls",
        "chat/ProviderConsentRules.kt" to "no drawing: rules",
        "chat/ShippingOutcome.kt" to "no drawing: state",
        "agent/PaymentCoverModels.kt" to "no drawing: models",
        "agent/ScheduleGrantModels.kt" to "no drawing: models",
        "agent/TaskGrantModels.kt" to "no drawing: models",
        "agent/PendingApproval.kt" to "no drawing: state",
        "agent/RecipientAllows.kt" to "no drawing: state",
    )

    /** "file | first argument (whitespace folded)" -> why it is not an outside text. */
    private val allowed: Map<String, String> = mapOf(
        "chat/PurchaseUi.kt | SiteTile.letter(b.host, b.title)" to "a tile letter the app makes from the host",
        "chat/PurchaseUi.kt | site" to "the browser view card: the host of the page the agent is on, read-only (nothing is approved or answered on it)",
        "chat/PurchaseUi.kt | line" to "the browser view card: the title of the page the agent is on, read-only",
        "chat/PurchaseUi.kt | title" to "the browser view card: the full-screen viewer's title, read-only",
        "chat/PurchaseUi.kt | word" to "the app's own word for how a card ended",
        "chat/PurchaseUi.kt | string(Res.string.order_quantity, item.quantity)" to "a number the app counts",
        "chat/PurchaseUi.kt | string(Res.string.chat_card_needed_left, CardCountdown.text(left))" to "a countdown the app computes",
        "chat/PurchaseUi.kt | cardSendErrorText(it.error)" to "the app's own sentence for a failed send",
        "chat/PaymentStepUi.kt | string(Res.string.pay_step_left, CardCountdown.text(left))" to "a countdown the app computes",
        "chat/PaymentStepUi.kt | PaymentStepRules.dots(taps).ifEmpty { string(Res.string.pay_step_pad_none) }" to "dots the app counts for the PIN taps",
        "chat/PaymentStepUi.kt | string(Res.string.chat_card_needed_left, CardCountdown.text(left))" to "a countdown the app computes",
        "chat/PaymentStepUi.kt | cardSendErrorText(it.error)" to "the app's own sentence for a failed send",
        "chat/ProviderConsent.kt | string(Res.string.consent_title, service)" to "the app's own service word",
        "chat/ProviderConsent.kt | it" to "the app's own sentence for a failed consent save",
        "chat/ReplyFieldViews.kt | string(Res.string.reply_number_range, lo, hi)" to "the numbers of the typed answer's own range",
        "chat/ReplyFieldViews.kt | PlanRules.circleLabel(d.getDisplayName(TextStyle.SHORT, locale), d.getDisplayName(TextStyle.NARROW, locale))" to "a weekday name from the platform's calendar",
        "chat/SecretSheet.kt | string(Res.string.secret_key_for, name)" to "the app's own sentence with the connector name the owner is saving a key for (the connector list is the app's own)",
        "chat/SecretSheet.kt | err" to "the app's own sentence for a failed key save",
        "chat/SecretSheet.kt | text" to "the app's own label of a key-entry field",
        "chat/ShippingFormCard.kt | msg" to "the app's own sentence for a failed address save",
        "agent/ApprovalEdit.kt | said" to "the app's own refusal sentence for the edit",
        "agent/ApprovalEdit.kt | string(Res.string.approval_edit_count, n, m)" to "numbers the app counts",
        "agent/ApprovalParts.kt | string(Res.string.agent_perm_asked, relText(a.askedAt))" to "a relative time the app computes",
        "agent/ApprovalParts.kt | string(when { approveStep -> Res.string.handover_verify_approve_body; verify -> Res.string.handover_verify_body; else -> Res.string.handover_body })" to "the app's own body by kind of hand-over",
        "agent/ApprovalParts.kt | ruleKind(r)" to "the app's own word for a rule kind",
        "agent/ApprovalParts.kt | plural(Res.plurals.agent_rule_uses, r.uses, r.uses)" to "a count the app keeps",
        "agent/PaymentCoverParts.kt | string(Res.string.paycover_cap, chat.kelo.app.wallet.moneyText(p.maxTotal, p.currency))" to "money the app formats from numbers",
        "agent/PaymentCoverParts.kt | string(Res.string.paycover_until, chat.kelo.app.my.dayTime(p.expiresAt * 1000))" to "a time the app formats",
        "agent/RecipientParts.kt | kind" to "the app's own word for a kind",
        "agent/RecipientParts.kt | string(Res.string.recipient_allow_since, relText(r.createdAt))" to "a relative time the app computes",
        "agent/ScheduleGrants.kt | string(Res.string.task_grant_row_left, n, if (g.isApply) g.totalCount else g.maxCount) + if (g.once) \" · \" + string(Res.string.task_grant_row_once) else \"\"" to "numbers the app counts and its own word",
        "chat/ConsentSheet.kt | it" to "the app's own sentence for a failed consent save",
        "chat/PaymentStepUi.kt | string( when (step.kind) { PaymentStep.KIND_PIN_PAD -> Res.string.pay_step_title_pin PaymentStep.KIND_OTP -> Res.string.pay_step_title_otp PaymentStep.KIND_PASSKEY -> Res.string.pay_step_title_passkey else -> Res.string.pay_step_title_app }, )" to "the app's own title by kind of step",
        "chat/PurchaseUi.kt | if (send.error == CardSendError.CANCELLED && !canDeny) string(Res.string.chat_card_error_cancelled_retry) else cardSendErrorText(send.error)" to "the app's own sentence for a failed send",
        "agent/ScheduleGrants.kt | string(Res.string.grant_spent, grantMoney(g.spentThisMonth, g.currency))" to "money the app formats from numbers",
        "chat/TripCardView.kt | string(TripCardRules.kindRes(leg.kind))" to "the app's own word for the kind of leg",
        "chat/TripCardView.kt | \"→\"" to "an arrow the app draws between two route ends",
        "chat/TripCardView.kt | string(Res.string.trip_card_duration, h, m)" to "hours and minutes the app computes",
        "chat/TripCardView.kt | string(res)" to "the app's own word for a flight status code",
        "chat/TripCardView.kt | string(Res.string.trip_card_departed_at, time)" to "a time the app formats",
        "chat/TripCardView.kt | string(Res.string.trip_card_expected, time)" to "a time the app formats",
    )

    private fun root(): File {
        val start = File("").absoluteFile
        return generateSequence(start) { it.parentFile }.flatMap { sequenceOf(File(it, "src/commonMain/kotlin/chat/kelo/app"), File(it, "shared/src/commonMain/kotlin/chat/kelo/app")) }
            .firstOrNull { it.isDirectory } ?: error("shared/src/commonMain not found from $start")
    }

    private fun firstArg(s: String, from: Int): String {
        var depth = 0
        var j = from
        while (j < s.length) {
            val c = s[j]
            if (c in "([{") depth++
            else if (c in ")]}") { if (depth == 0) break; depth-- }
            else if (c == ',' && depth == 0) break
            j++
        }
        return s.substring(from, j).trim()
    }

    private fun cardFiles(): List<String> = listOf("chat", "agent").flatMap { d ->
        File(root(), d).listFiles { f -> f.name.endsWith(".kt") && cardWords.containsMatchIn(f.name) }.orEmpty().map { "$d/${it.name}" }.sorted()
    }

    @Test fun noOutsideTextOnTheseCardsIsDrawnWithABareText() {
        val bad = ArrayList<String>()
        val used = HashSet<String>()
        val fixed = Regex("string\\(Res\\.string\\.\\w+\\)")
        for (f in cardFiles()) {
            if (f in notCards) continue
            val s = File(root(), f).readText()
            for (m in Regex("(?<![A-Za-z.])(Text|MutedText|ErrorText)\\(").findAll(s)) {
                val a = firstArg(s, m.range.last + 1).split(Regex("\\s+")).joinToString(" ")
                if (fixed.matches(a) || (a.startsWith("string(if") && !a.contains("+"))) continue
                val key = "$f | $a"
                if (key in allowed) { used.add(key); continue }
                val line = s.substring(0, m.range.first).count { it == '\n' } + 1
                bad.add("$f:$line  ${a.take(100)}")
            }
        }
        assertEquals("a text drawn without ApprovalValueText (convert it, or list it EXACTLY in `allowed` with the reason it is not outside text):\n" + bad.joinToString("\n"), 0, bad.size)
        assertEquals("entries of `allowed` that no longer match any call (remove them)", emptySet<String>(), allowed.keys - used)
    }

    @Test fun everyNotCardFileExistsAndIsNamedLikeACardPart() {
        for (f in notCards.keys) assertTrue("$f is listed in notCards but is not a card-named file", f in cardFiles())
    }
}
