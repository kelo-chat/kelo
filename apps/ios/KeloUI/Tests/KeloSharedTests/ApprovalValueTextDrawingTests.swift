import SwiftUI
import Testing
import KeloCore
@testable import KeloShared

/// How a mark is drawn on the iPhone (brief 3.2, 3.3): in the mark style, between U+2066 and U+2069; text is not in that style. Kotlin twin:
/// ApprovalShownVectorsTest.aMarkIsDrawnInTheMarkStyleBetweenIsolatesAndTextIsNot.
struct ApprovalValueTextDrawingTests {
    @Test func aMarkIsDrawnInTheMarkStyleBetweenIsolatesAndTextIsNot() {
        var style = AttributeContainer()
        style.foregroundColor = .red
        let pieces = ApprovalText.pieces("pay \u{202E}moc.live\u{202C} now")
        let drawn = ApprovalValueText.drawn(pieces, mark: style)
        #expect(String(drawn.characters) == "pay \u{2066}\u{27E6}U+202E\u{27E7}\u{2069}moc.live\u{2066}\u{27E6}U+202C\u{27E7}\u{2069} now")
        var marks = 0
        for run in drawn.runs {
            let s = String(drawn[run.range].characters)
            if run.foregroundColor == .red {
                marks += 1
                #expect(s.hasPrefix("\u{27E6}U+"))
            } else {
                #expect(!s.contains("\u{27E6}"))
            }
        }
        #expect(marks == 2)
        let all = Array(String(drawn.characters).unicodeScalars)
        for (i, ch) in all.enumerated() where ch == "\u{27E6}" { #expect(all[i - 1] == "\u{2066}") }
        for (i, ch) in all.enumerated() where ch == "\u{27E7}" { #expect(all[i + 1] == "\u{2069}") }
    }
}
