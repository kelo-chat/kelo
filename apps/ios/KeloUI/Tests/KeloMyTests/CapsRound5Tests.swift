import Testing
import Foundation
import KeloCore
@testable import KeloMy

@Suite struct CapsRound5Tests {
    // round 5: a provider key is not refused by a length cap on the phone (the server checks it)
    @Test func aLongProviderKeyIsNotRefusedOnThePhone() {
        #expect(BriefingSettingsRules.keyOK(String(repeating: "k", count: 600)))
        #expect(!BriefingSettingsRules.keyOK("short"))
    }
}

@Suite struct AvatarFitTests {
    // round 5: a picked picture goes up whole when it fits the server's 2 MB; otherwise its sides are halved (Android does the same)
    @Test func aPictureThatFitsGoesUpWhole() {
        #expect(AvatarRules.firstFitting({ _ in Int?(1_500_000) }, byteCount: { $0 }) == 1_500_000)
    }

    @Test func aBigPictureIsHalvedUntilItFits() {
        #expect(AvatarRules.firstFitting({ s -> Int? in Int(3_000_000 * s * s) }, byteCount: { $0 }) == 750_000)
    }

    @Test func noSizeFitsWhenEveryCandidateIsTooBig() {
        #expect(AvatarRules.firstFitting({ _ in Int?(9_000_000) }, byteCount: { $0 }) == nil)
    }
}
