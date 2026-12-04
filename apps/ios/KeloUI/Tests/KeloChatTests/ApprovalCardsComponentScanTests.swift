import Foundation
import Testing

/// Every text of an approval, payment, preapproval, permission or answer card that came from outside goes through ApprovalValueText
/// (briefs/p-approval-shown-rule.md section 6). This scans EVERY Swift file of the card folders (KeloChat/Views, KeloShared/Design, KeloWork) whose
/// name says it is a card part (a new card file is scanned by default), plus the two settings pages that show permissions and preapprovals; a file
/// that is not such a card is listed in `notCards` with the reason. In a scanned file a bare Text( / MutedText( / ErrorText( whose first argument is
/// not one of the app's own fixed strings must be listed in `allowed` EXACTLY (file, the whole first argument) with the reason it is not an outside
/// text. Nothing is allowed by prefix. (ResultLine and FactRow draw their text through the component themselves.) Kotlin twin:
/// ApprovalCardsComponentScanTest.
struct ApprovalCardsComponentScanTests {
    static let cardWords = try! NSRegularExpression(pattern: "(Card|Approval|Payment|Purchase|Grant|Recipient|Reply|Ask|Shipping|Login|Order|Preapproval|Location|Consent|Secret|Permission|Choices)")
    static let folders = ["KeloChat/Views", "KeloShared/Design", "KeloWork"]
    static let extra = ["KeloMy/Pages/PermissionsPage.swift", "KeloMy/Pages/PaymentCoverViews.swift"]

    /// Files whose name matches but that are not an approval, payment, permission or answer card: why.
    static let notCards: [String: String] = [
        "KeloChat/Views/CallCardView.swift": "the call history card: read-only",
        "KeloShared/Design/ApprovalValueText.swift": "the component itself",
    ]

    /// "file | first argument (whitespace folded)" -> why it is not an outside text.
    static let allowed: [String: String] = [
        "KeloChat/Views/TripCardView.swift | L(TripCardRules.kindKey(leg.kind))": "the app's own word for the kind of leg",
        "KeloChat/Views/TripCardView.swift | \"→\"": "an arrow the app draws between two route ends",
        "KeloChat/Views/TripCardView.swift | L(R.string.trip_card_duration, d.hours, d.minutes)": "hours and minutes the app computes",
        "KeloChat/Views/TripCardView.swift | L(R.string.trip_card_departed_at, time)": "a time the app formats",
        "KeloChat/Views/TripCardView.swift | L(R.string.trip_card_expected, time)": "a time the app formats",
        "KeloChat/Views/CardViews.swift | word": "the app's own word for how a card ended",
        "KeloChat/Views/CardViews.swift | ChatWords.cardSendError(e)": "the app's own sentence for a failed send",
        "KeloChat/Views/CardViews.swift | e == .cancelled && !canDeny ? L(R.string.chat_card_error_cancelled_retry) : ChatWords.cardSendError(e)": "the app's own sentence for a failed send",
        "KeloChat/Views/CardViews.swift | L(R.string.chat_card_needed_left, CardCountdown.text(left))": "a time the app computes",
        "KeloChat/Views/CardViews.swift | L(cover.bySchedule ? R.string.chat_payment_cover_schedule : R.string.chat_payment_cover_order)": "one of the app's own fixed sentences (no value in it)",
        "KeloChat/Views/CardViews.swift | L(R.string.shipping_ask_done, place)": "the owner's own saved place name on an answered question",
        "KeloChat/Views/CardViews.swift | SiteTile.letter(host: browser.host, title: browser.title)": "a tile letter the app makes from the host",
        "KeloChat/Views/CardViews.swift | TokenText.fit(site)": "the browser view card: the host of the page the agent is on, read-only (nothing is approved or answered on it)",
        "KeloChat/Views/CardViews.swift | !browser.device && browser.hosts.count > 1 ? L(R.string.chat_browser_step_sites, step, browser.hosts.count) : step": "the browser view card: the agent's current step, read-only",
        "KeloChat/Views/CardViews.swift | title": "the browser view card: the full-screen viewer's title, read-only",
        "KeloChat/Views/CardViews.swift | L(R.string.ios_chat_connect_title, name)": "the connect-an-app card: the connector name comes from the app's own connector catalog",
        "KeloChat/Views/CardViews.swift | L(R.string.connector_connected_name, name)": "the connect-an-app card: the connector name comes from the app's own connector catalog",
        "KeloChat/Views/ChatAskCard.swift | L(R.string.agent_perm_asked, RelWords.of(a.askedAt))": "a time the app computes",
        "KeloChat/Views/ChatAskCard.swift | L(approveStep ? R.string.handover_verify_approve_body : (verify ? R.string.handover_verify_body : R.string.handover_body))": "one of the app's own fixed sentences (no value in it)",
        "KeloChat/Views/ConsentSheet.swift | error": "the app's own sentence for a failed consent save",
        "KeloChat/Views/LocationAndFileViews.swift | whole ? file.name : short": "the name of a file the owner attached to his own message (a tap shows it whole: main's chip rule)",
        "KeloChat/Views/PaymentStepViews.swift | L(copied ? R.string.pay_step_copied : R.string.pay_step_tap_copy)": "one of the app's own fixed sentences (no value in it)",
        "KeloChat/Views/PaymentStepViews.swift | L(R.string.pay_step_left, PaymentStepRules.clock(left))": "a time the app computes",
        "KeloChat/Views/PaymentStepViews.swift | dots.isEmpty ? L(R.string.pay_step_pad_none) : dots": "dots the app counts for the PIN taps",
        "KeloChat/Views/PaymentStepViews.swift | L(R.string.chat_card_needed_left, PaymentStepRules.clock(left))": "a time the app computes",
        "KeloChat/Views/PaymentStepViews.swift | ChatWords.cardSendError(e)": "the app's own sentence for a failed send",
        "KeloChat/Views/ReplyFieldViews.swift | L(R.string.reply_number_range, lo, hi)": "numbers, money or a time the app counts and formats",
        "KeloChat/Views/ReplyFieldViews.swift | ReplyFieldWords.circleLabel(d)": "a weekday name from the platform's calendar",
        "KeloChat/Views/SecretSheet.swift | err": "the app's own sentence for a failed key save",
        "KeloChat/Views/SecretSheet.swift | L(R.string.secret_key_for, name)": "the app's own sentence with the connector name the owner is saving a key for (the connector list is the app's own)",
        "KeloChat/Views/ShippingViews.swift | e": "the app's own sentence for a failed address save",
        "KeloShared/Design/ApprovalEdit.swift | L(problem == .empty ? R.string.approval_edit_empty : R.string.approval_edit_too_long)": "one of the app's own fixed sentences (no value in it)",
        "KeloShared/Design/ApprovalEdit.swift | L(R.string.approval_edit_count, counter.count, counter.max)": "numbers, money or a time the app counts and formats",
        "KeloShared/Design/ApprovalRecordRow.swift | when": "a time the app computes",
        "KeloShared/Design/LoginSheet.swift | L(LoginSheetRules.title(login: login))": "one of the app's own fixed sentences (no value in it)",
        "KeloShared/Design/LoginSheet.swift | text": "the app's own label of a checkbox",
        "KeloShared/Design/LoginSheet.swift | problem": "the app's own sentence for a failed login save",
        "KeloShared/Design/OfferCard.swift | \"\\(i + 1).\"": "a step number the app counts",
        "KeloShared/Design/OfferCard.swift | expanded ? L(R.string.offer_steps_fewer) : L(R.string.offer_steps_show_all, offer.steps.count)": "numbers, money or a time the app counts and formats",
        "KeloShared/Design/OfferCard.swift | L(R.string.offer_checked, RelWords.of(checkedAt))": "a time the app computes",
        "KeloShared/Design/OfferCard.swift | L(R.string.offer_dismiss) + \" ▾\"": "the app's own word",
        "KeloShared/Design/OrderParts.swift | L(R.string.order_quantity, item.quantity)": "numbers, money or a time the app counts and formats",
        "KeloShared/Design/OrderParts.swift | title": "the app's own heading of an order part",
        "KeloShared/Design/SecretEntryViews.swift | words(SecretEntryWords.title(r))": "the app's own title by kind of entry",
        "KeloShared/Design/SecretEntryViews.swift | words((f.key, f.arg))": "the app's own labels of the entry fields",
        "KeloShared/Design/SecretEntryViews.swift | problem": "the app's own sentence for a failed key entry",
        "KeloShared/Design/SecretEntryViews.swift | L(title(mode))": "one of the app's own fixed sentences (no value in it)",
        "KeloShared/Design/SecretEntryViews.swift | L(help(mode))": "one of the app's own fixed sentences (no value in it)",
        "KeloShared/Design/TaskGrantParts.swift | L(ch.allowDelete ? R.string.task_grant_delete_yes : R.string.task_grant_delete_no)": "one of the app's own fixed sentences (no value in it)",
        "KeloWork/WorkCards.swift | L(R.string.agent_perm_asked, WorkText.rel(a.askedAt))": "a time the app computes",
        "KeloWork/WorkCards.swift | L(approveStep ? R.string.handover_verify_approve_body : (verify ? R.string.handover_verify_body : R.string.handover_body))": "one of the app's own fixed sentences (no value in it)",
        "KeloWork/WorkCards.swift | L(R.string.followup_hold_since, WorkText.rel(f.createdAt))": "a time the app computes",
        "KeloWork/WorkCards.swift | WorkText.rel(r.createdAt)": "a time the app computes",
        "KeloWork/WorkCards.swift | WorkText.followupAction(step)": "the app's own word for a follow-up step",
        "KeloMy/Pages/PermissionsPage.swift | P(R.plurals.my_perm_waiting, pending.count, pending.count)": "numbers, money or a time the app counts and formats",
        "KeloMy/Pages/PermissionsPage.swift | trailKindWord(r.kind)": "the app's own word for a kind",
        "KeloMy/Pages/PermissionsPage.swift | L(R.string.recipient_allow_since, MyFormat.agoText(r.createdAt))": "a time the app computes",
        "KeloMy/Pages/PermissionsPage.swift | P(R.plurals.agent_rule_uses, r.uses, r.uses)": "numbers, money or a time the app counts and formats",
        "KeloMy/Pages/PermissionsPage.swift | L(feature.title)": "one of the app's own fixed sentences (no value in it)",
        "KeloMy/Pages/PermissionsPage.swift | label": "the app's own status word of a feature",
        "KeloMy/Pages/PermissionsPage.swift | L(feature.does)": "one of the app's own fixed sentences (no value in it)",
        "KeloMy/Pages/PermissionsPage.swift | L(feature.sends)": "one of the app's own fixed sentences (no value in it)",
        "KeloMy/Pages/PermissionsPage.swift | st.busy && last == 0 ? L(R.string.device_sending) : (last == 0 ? L(R.string.device_auto_never) : L(R.string.device_auto, MyFormat.agoText(last)) + (count > 0 ? \" · \\(count)\" : \"\"))": "a time the app computes",
        "KeloMy/Pages/PermissionsPage.swift | L(PhoneSendRules.failedText(tooLarge: st.tooLarge))": "the app's own sentence for a failed send",
        "KeloMy/Pages/PermissionsPage.swift | text": "a choice's own label in the app's settings list",
        "KeloMy/Pages/PaymentCoverViews.swift | L(R.string.paycover_cap, MyFormat.money(p.maxTotal, currency: p.currency))": "numbers, money or a time the app counts and formats",
        "KeloMy/Pages/PaymentCoverViews.swift | L(R.string.paycover_until, MyFormat.dayTime(Double(p.expiresAt)))": "a time the app computes",
    ]

    static func firstArg(_ s: [Character], _ from: Int) -> String {
        var depth = 0, j = from
        while j < s.count {
            let c = s[j]
            if "([{".contains(c) { depth += 1 } else if ")]}".contains(c) { if depth == 0 { break }; depth -= 1 } else if c == "," && depth == 0 { break }
            j += 1
        }
        return String(s[from..<j]).trimmingCharacters(in: .whitespacesAndNewlines)
    }

    static func sources() -> URL {
        var root = URL(fileURLWithPath: #filePath)
        for _ in 0..<3 { root.deleteLastPathComponent() }   // .../KeloUI
        return root.appendingPathComponent("Sources")
    }

    static func cardFiles() throws -> [String] {
        var out: [String] = []
        for d in folders {
            let names = try FileManager.default.contentsOfDirectory(atPath: sources().appendingPathComponent(d).path).sorted()
            for n in names where n.hasSuffix(".swift") && cardWords.firstMatch(in: n, range: NSRange(n.startIndex..., in: n)) != nil { out.append("\(d)/\(n)") }
        }
        return out + extra
    }

    @Test func noOutsideTextOnTheseCardsIsDrawnWithABareText() throws {
        var bad: [String] = []
        var used = Set<String>()
        let fixed = try NSRegularExpression(pattern: #"^L\(R\.string\.\w+\)$|^L\(\w+\)$"#)
        for f in try Self.cardFiles() where Self.notCards[f] == nil {
            let text = try String(contentsOf: Self.sources().appendingPathComponent(f), encoding: .utf8)
            let chars = Array(text)
            var i = 0
            while i < chars.count {
                var name: String? = nil
                for n in ["MutedText(", "ErrorText(", "Text("] where i + n.count <= chars.count && String(chars[i..<(i + n.count)]) == n { name = n; break }
                if let name, i == 0 || !(chars[i - 1].isLetter || chars[i - 1] == ".") {
                    let a = Self.firstArg(chars, i + name.count).split(whereSeparator: { $0.isWhitespace }).joined(separator: " ")
                    let isFixed = fixed.firstMatch(in: a, range: NSRange(a.startIndex..., in: a)) != nil
                    let key = "\(f) | \(a)"
                    if isFixed { i += 1; continue }
                    if Self.allowed[key] != nil { used.insert(key) } else {
                        let line = chars[0..<i].filter { $0 == "\n" }.count + 1
                        bad.append("\(f):\(line)  \(a.prefix(100))")
                    }
                }
                i += 1
            }
        }
        #expect(bad.isEmpty, "a text drawn without ApprovalValueText (convert it, or list it EXACTLY in `allowed` with the reason it is not outside text):\n\(bad.joined(separator: "\n"))")
        #expect(Set(Self.allowed.keys).subtracting(used).isEmpty, "entries of `allowed` that no longer match any call (remove them): \(Set(Self.allowed.keys).subtracting(used))")
    }

    @Test func everyNotCardFileExistsAndIsNamedLikeACardPart() throws {
        let all = try Self.cardFiles()
        for f in Self.notCards.keys { #expect(all.contains(f), "\(f) is listed in notCards but is not a card-named file") }
    }
}
