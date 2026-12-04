import CryptoKit
import Foundation
import Testing
@testable import KeloCore

/// The approval text rule (ApprovalText) against the vectors every platform shares (apps/shared/test-vectors/approval-shown.json).
struct ApprovalShownVectorsTests {
    private static func document() throws -> [String: Any] {
        var root = URL(fileURLWithPath: #filePath)
        while root.path != "/" {
            root = root.deletingLastPathComponent()
            let file = root.appendingPathComponent("apps/shared/test-vectors/approval-shown.json")
            if FileManager.default.fileExists(atPath: file.path) {
                return try JSONSerialization.jsonObject(with: Data(contentsOf: file)) as! [String: Any]
            }
        }
        throw NSError(domain: "vectors", code: 1)
    }

    /// `0061 0301*30 0062` -> the string (D800-DFFF cannot be a Swift scalar: it is U+FFFD, which is what the rule's first step makes of it).
    private static func decode(_ spec: String) -> String {
        var s = String.UnicodeScalarView()
        for tok in spec.split(separator: " ") {
            let parts = tok.split(separator: "*")
            var cp = UInt32(parts[0], radix: 16)!
            if (0xD800...0xDFFF).contains(cp) { cp = 0xFFFD }
            for _ in 0..<(parts.count > 1 ? Int(parts[1])! : 1) { s.append(Unicode.Scalar(cp)!) }
        }
        return String(s)
    }

    private static func pieces(_ v: [String: Any]) -> [ShownPiece] {
        (v["pieces"] as! [[String: Any]]).map { o in
            if let t = o["text"] as? String { return .text(decode(t)) }
            if let c = o["cp"] as? String { return .cp(UInt32(c, radix: 16)!, o["n"] as! Int) }
            if let l = o["lines"] as? Int { return .lines(l, o["hidden"] as! Int) }
            return .flood(o["flood"] as! Int)
        }
    }

    @Test func everyPlatformGivesTheVectorsOutput() throws {
        let doc = try Self.document()
        for v in doc["vectors"] as! [[String: Any]] {
            let name = v["name"] as! String
            let got = ApprovalText.pieces(Self.decode(v["in"] as! String))
            #expect(got == Self.pieces(v), "pieces of \(name)")
            #expect(ApprovalText.plain(got) == (v["plain"] as! String), "plain of \(name)")
        }
    }

    @Test func everyRuleHasAVector() throws {
        let doc = try Self.document()
        let have = Set((doc["vectors"] as! [[String: Any]]).map { $0["rule"] as! String })
        let need: Set<String> = ["S1", "S2", "S3", "S4", "S5", "K1", "K2", "K3", "K4", "K5", "K6", "K7", "M1", "M2", "M3", "M4", "M5"]
        #expect(need.subtracting(have).isEmpty)
    }

    @Test func theTableIsTheOneTheVectorsWereMadeWith() throws {
        let doc = try Self.document()
        #expect(doc["unicode"] as? String == ApprovalTextTable.version)
        #expect(doc["table_sha256"] as? String == ApprovalTextTable.sha256)
        // the data itself hashes to the pinned value (gen.py: sha256 of version, ranges, variants and tag sequences, one per line)
        let data = ApprovalTextTable.version + "\n" + ApprovalTextTable.ranges + "\n" + ApprovalTextTable.variants + "\n" + ApprovalTextTable.tagSequences
        #expect(SHA256.hash(data: Data(data.utf8)).map { String(format: "%02x", $0) }.joined() == ApprovalTextTable.sha256)
        #expect(doc["space_run"] as? Int == ApprovalText.spaceRun)
    }

    /// The work `block` does in ApprovalText (code points classified, pieces emitted): a count, not a time.
    private func work(_ block: () -> Void) -> Int {
        let w = ApprovalText.WorkCount()
        ApprovalText.$work.withValue(w) { block() }
        return w.n
    }

    @Test func doublingAFloodDoesNotMoreThanTriplesTheWork() {
        let cases: [(String, Int, (Int) -> String)] = [
            ("U+200B", 1_048_576, { "a" + String(repeating: "\u{200B}", count: $0) + "b" }),
            ("U+0301", 300_000, { "a" + String(repeating: "\u{0301}", count: $0) + "b" }),
            ("short lines", 500_000, { String(repeating: "x\n", count: $0) }),                 // review M3: a million short lines was quadratic
            ("short lines with marks", 250_000, { String(repeating: "x\u{200B}\n", count: $0) }),
        ]
        for (name, n, make) in cases {
            let small = make(n), big = make(n * 2)
            let w1 = work { _ = ApprovalText.pieces(small) }
            let w2 = work { _ = ApprovalText.pieces(big) }
            #expect(w2 < 3 * w1, "\(name): \(n) -> \(n * 2) did \(w1) steps -> \(w2) steps")
            #expect(ApprovalText.pieces(small) == ApprovalText.piecesCached(small))
        }
    }
}

#if canImport(CoreText)
import CoreText

extension ApprovalShownVectorsTests {
    /// The characters of `text` left to right as CoreText lays the line out (base direction natural), without those in `skip`.
    private static func visual(_ text: String, skip: (UInt16) -> Bool) -> [UInt16] {
        let ns = NSAttributedString(string: text)
        let line = CTLineCreateWithAttributedString(ns)
        let units = Array(text.utf16)
        var out: [UInt16] = []
        for case let run as CTRun in (CTLineGetGlyphRuns(line) as NSArray) {
            let r = CTRunGetStringRange(run)
            let rtl = CTRunGetStatus(run).contains(.rightToLeft)
            let range = Array(r.location..<(r.location + r.length))
            for i in (rtl ? range.reversed() : range) { out.append(units[i]) }
        }
        return out.filter { !skip($0) }
    }

    @Test func aKeptDirectionMarkNeverChangesTheOrderOfAnythingOnScreen() throws {
        // Revision 1 (M2): the vectors with a direction mark; the drawn text with the kept marks and the same text without them read the same
        let doc = try Self.document()
        var checked = 0
        for v in doc["vectors"] as! [[String: Any]] {
            let name = v["name"] as! String
            guard name.hasPrefix("m2-") || ["rlm-hebrew", "alm-arabic", "lrm-after-latin"].contains(name) else { continue }
            let pieces = ApprovalText.pieces(Self.decode(v["in"] as! String))
            var drawn = ""
            for p in pieces { if case .text(let t) = p { drawn += t } else { drawn += "\u{2066}" + ApprovalText.markText(p) + "\u{2069}" } }
            let isMark: (UInt16) -> Bool = { $0 == 0x200E || $0 == 0x200F || $0 == 0x061C }
            let without = String(String.UnicodeScalarView(drawn.unicodeScalars.filter { !isMark(UInt16($0.value & 0xFFFF)) || $0.value > 0xFFFF }))
            #expect(Self.visual(without, skip: { _ in false }) == Self.visual(drawn, skip: isMark), "order of \(name)")
            checked += 1
        }
        #expect(checked >= 8)
    }
}
#endif
