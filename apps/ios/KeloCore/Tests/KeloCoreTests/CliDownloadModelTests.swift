import Testing
import Foundation
@testable import KeloCore

// Claude / Antigravity download on the server (brief card 4, I-0 / I-1 / I-7): the `download` of a provider row and the DELETE answer.
@Suite struct CliDownloadModelTests {
    @Test func theFinalViewIsReadWhereItIs() throws {
        let d = try JSONDecoder().decode(CliDownload.self, from: Data("""
        {"state":"ready","step":"starting","can_manage":true,
         "message":"Ready.","error":"","size":123456,"took":42.5,"started_at":0.0,"product":"claude",
         "restart":true,"cancel_late":true,"login_removed":true,"warning":"Kept."}
        """.utf8))
        #expect(d.state == "ready")
        #expect(d.step == "starting")
        #expect(d.canManage)
        #expect(d.message == "Ready.")
        #expect(d.error == "")
        #expect(d.size == 123456)
        #expect(d.took == 42.5)
        #expect(d.startedAt == 0)          // 0 is kept as 0 (= unknown), not turned into nil
        #expect(d.product == "claude")
        #expect(d.restart)
        #expect(d.cancelLate)
        #expect(d.loginRemoved)
        #expect(d.warning == "Kept.")
    }

    @Test func theDeleteAnswerCarriesItsResultInsideDownload() throws {
        let r = try JSONDecoder().decode(CliDeleteResult.self, from: Data("""
        {"ok":true,"fallback_cleared":true,"background_cleared":false,
         "download":{"state":"absent","can_manage":true,"message":"Removed.","product":"agy","login_removed":true,"warning":"Left."}}
        """.utf8))
        #expect(r.ok)
        #expect(r.fallbackCleared)
        #expect(!r.backgroundCleared)
        #expect(r.download?.loginRemoved == true)
        #expect(r.download?.warning == "Left.")
    }
}
