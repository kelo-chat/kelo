import Testing
import Foundation
@testable import KeloCore

/// What the owner approves is shown whole (briefs/p-caps-approval-cards-apps.md): no open payment step is dropped, a long token goes to the block.
@Suite struct CapsApprovalCardsTests {
    @Test func aValueWithAVeryLongTokenIsDrawnAsABlockSoItIsShownWhole() {
        let host = String(repeating: "a", count: 45) + ".example.com"
        #expect(ApprovalLine(label: "Site", value: host).block)
        #expect(ApprovalLine.longestToken(host) > ApprovalLine.rowMax)
        #expect(!ApprovalLine(label: "Site", value: "github.com").block)
        #expect(!ApprovalLine(label: "Note", value: "two short words here").block)
        #expect(ApprovalLine.longestToken("") == 0)
    }

    private func step(_ id: Int, _ state: String = "waiting") throws -> PaymentStep {
        let json = try JSON.parse(#"{"type":"payment_step","step_id":"ps_\#(id)","kind":"app","state":"\#(state)","site":"s.example","opened_at":\#(id).0}"#)
        return try #require(PaymentStep.parse(json))
    }

    @Test func everyOpenPaymentStepIsKept() throws {
        let fresh = try (1...15).map { try step($0) }
        let kept = PaymentStepRules.refresh([], fresh)
        #expect(kept.count == 15)
        #expect(PaymentStepRules.visible(kept).count == 15)
    }

    @Test func anEndedStepFoldsButOpenOnesStayWithFifteenEnded() throws {
        let ended = try (1...15).map { try step($0, "done") }
        let shown = PaymentStepRules.visible(PaymentStepRules.refresh(ended, [try step(99)]))
        #expect(shown.contains { $0.stepId == "ps_99" })
    }

    @Test func olderEndedStepsAreCountedNotSilentlyDropped() throws {
        let ended = try (1...15).map { try step($0, "done") }
        let open = try step(99)
        let all = PaymentStepRules.refresh(ended, [open])
        #expect(PaymentStepRules.hiddenEnded(all) == 14)
        #expect(PaymentStepRules.hiddenEnded([open]) == 0)
        #expect(PaymentStepRules.hiddenEnded(Array(ended.prefix(1))) == 0)
    }

    // ---- Revision 1: what is drawn is what is there ----------------------------------------------------------------------------
    @Test func aRunOfBlankLinesIsOneCodeWrittenMarkerWithItsCount() {
        let raw = (["pay 5,000 KRW to shop.example"] + Array(repeating: "", count: 500) + ["and 900,000 KRW to evil"]).joined(separator: "\n")
        #expect(ApprovalText.shown(raw) == "pay 5,000 KRW to shop.example\n⟦⏎×500⟧\nand 900,000 KRW to evil")
        #expect(ApprovalText.shown("a\n\nb") == "a\n\nb")
        #expect(ApprovalText.shown("a\r\n\r\n\r\nb") == "a\n⟦⏎×2⟧\nb")
    }

    @Test func invisibleAndBidiCharactersAreDrawnAsVisibleMarks() {
        #expect(ApprovalText.shown("a\u{200B}b") == "a⟦U+200B⟧b")
        #expect(ApprovalText.shown("\u{202E}evil") == "⟦U+202E⟧evil")
        #expect(ApprovalText.shown("x\u{E0041}y") == "x⟦U+E0041⟧y")
        #expect(ApprovalText.shown("a\u{0007}b") == "a⟦U+0007⟧b")
        #expect(ApprovalText.shown("가나다 abc\tdef") == "가나다 abc\tdef")
    }

    @Test func aOneMegabyteValueIsMadeReadyWithoutHanging() {
        let raw = String(repeating: "x", count: 500_000) + String(repeating: "\n", count: 200_000) + String(repeating: "y", count: 300_000)
        let start = Date()
        let shown = ApprovalText.shown(raw)
        let ms = Int(Date().timeIntervalSince(start) * 1000)
        print("ApprovalText.shown of 1 MB: \(ms) ms")
        #expect(ms < 5_000)
        #expect(shown == String(repeating: "x", count: 500_000) + "\n⟦⏎×199999⟧\n" + String(repeating: "y", count: 300_000))
    }

    @Test func theSameLongValueIsMadeOnceAndGivesTheSameText() {
        let value = String(repeating: "a\u{202E}b ", count: 50)
        #expect(ApprovalText.shownCached(value) == ApprovalText.shown(value))
        #expect(ApprovalText.shownCached(value) == ApprovalText.shown(value))
    }

    @Test func tappingTheFoldShowsEveryEndedStep() throws {
        let ended = try (1...15).map { try step($0, "done") }
        let all = PaymentStepRules.refresh(ended, [try step(99)])
        #expect(PaymentStepRules.visible(all).count == 2)
        #expect(PaymentStepRules.visible(all, showEnded: true).count == 16)
    }
}
