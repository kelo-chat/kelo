import SwiftUI
import KeloCore

/// The ONE text view for every text of an approval, payment, preapproval or permission card that came from outside (a payee site, an item name,
/// a recipient, a label, a permission row, a message the phone will send): it draws the value through `ApprovalText` (the pieces, remembered per
/// value), whole, with no line limit and no scroll box. Text is drawn as it is; each mark in a style plain text cannot have (monospaced, the muted
/// ink, a subtle background: only colours that exist), wrapped in isolates so it reads left to right inside any text. A call site never draws such
/// a text with a bare Text(): a scan test fails when one does. Android twin: ApprovalValueText (chat/ApprovalText.kt).
public struct ApprovalValueText: View {
    let text: String
    @Environment(\.kelo) private var c

    public init(_ text: String) { self.text = text }

    public var body: some View {
        Text(Self.drawn(ApprovalText.piecesCached(text), mark: Self.markStyle(muted: c.muted, background: c.line)))
            .fixedSize(horizontal: false, vertical: true)
    }

    /// The attributes of a mark.
    static func markStyle(muted: Color, background: Color) -> AttributeContainer {
        var a = AttributeContainer()
        a.font = .system(.body, design: .monospaced)
        a.foregroundColor = muted
        a.backgroundColor = background
        return a
    }

    /// The string as drawn: text as it is; each mark in the mark style, wrapped in LRI .. PDI (the app's own isolates: any U+2066/2069 in a value is itself a mark).
    static func drawn(_ pieces: [ShownPiece], mark: AttributeContainer) -> AttributedString {
        var out = AttributedString()
        for p in pieces {
            if case .text(let t) = p { out.append(AttributedString(t)); continue }
            out.append(AttributedString("\u{2066}"))
            var m = AttributedString(ApprovalText.markText(p))
            m.mergeAttributes(mark)
            out.append(m)
            out.append(AttributedString("\u{2069}"))
        }
        return out
    }
}
