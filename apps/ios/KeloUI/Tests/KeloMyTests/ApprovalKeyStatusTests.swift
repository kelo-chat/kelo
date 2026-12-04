import Testing
import Foundation
import KeloCore
@testable import KeloShared

/// The line a failed approval-key registration is told in (Devices, an open payment card): two states speak, the rest are silent.
@MainActor @Suite struct ApprovalKeyStatusTests {
    @Test func onlyThePairAgainAndRefusedStatesHaveALine() {
        let s = ApprovalKeyStatus()
        #expect(s.line(for: "https://k.example") == nil)
        s.set(.pairAgain, for: "https://k.example")
        #expect(s.line(for: "https://k.example") == L(R.string.approval_key_pair_again))
        s.set(.refused, for: "https://k.example")
        #expect(s.line(for: "https://k.example") == L(R.string.approval_key_not_registered))
        for quiet in [ApprovalKeyState.unknown, .registered, .serverTooOld] {
            s.set(quiet, for: "https://k.example")
            #expect(s.line(for: "https://k.example") == nil)
        }
    }

    @Test func theSameServerWhateverItsSpelling() {
        let s = ApprovalKeyStatus()
        s.set(.pairAgain, for: "https://K.example/")
        #expect(s.line(for: "https://k.example") != nil)
        #expect(s.line(for: "https://other.example") == nil)
    }
}

extension ApprovalKeyStatusTests {
    @Test func theLineIsForTheServerAskedAboutNotTheLastOneSet() {
        let s = ApprovalKeyStatus()
        s.set(.pairAgain, for: "https://a.example")
        s.set(.registered, for: "https://b.example")
        #expect(s.line(for: "https://a.example") != nil)          // A still says it
        #expect(s.line(for: "https://b.example") == nil)          // B never shows A's line
        s.clear("https://a.example")
        #expect(s.line(for: "https://a.example") == nil)
    }
}
