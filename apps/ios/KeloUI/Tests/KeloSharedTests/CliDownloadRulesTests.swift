import Testing
import Foundation
import KeloCore
import KeloShared

// Claude / Antigravity download rules (brief card 4, I-2 / I-7): the same names and answers as Kotlin chat/CliDownloadRules.kt.
@MainActor @Suite struct CliDownloadRulesTests {
    private func dl(_ fields: String) throws -> CliDownload {
        try JSONDecoder().decode(CliDownload.self, from: Data("{\(fields)}".utf8))
    }
    private func provider(_ json: String) throws -> ModelProvider {
        try JSONDecoder().decode(ModelProvider.self, from: Data(json.utf8))
    }

    @Test func offeredOnlyForAbsentOrFailedWhenItCanBeManaged() throws {
        #expect(CliDownloadRules.offered(try dl(#""state":"absent","can_manage":true"#)))
        #expect(CliDownloadRules.offered(try dl(#""state":"failed","can_manage":true"#)))
        #expect(!CliDownloadRules.offered(try dl(#""state":"ready","can_manage":true"#)))
        #expect(!CliDownloadRules.offered(try dl(#""state":"absent","can_manage":false"#)))
        #expect(!CliDownloadRules.offered(nil))
    }

    @Test func noStartedAtMeansNoElapsedLineAtAll() {
        #expect(CliDownloadRules.elapsedMinutes(startedAt: nil, now: 1000) == nil)
        #expect(CliDownloadRules.elapsedMinutes(startedAt: 0, now: 1000) == nil)
        #expect(CliDownloadRules.elapsedMinutes(startedAt: -1, now: 1000) == nil)
        #expect(CliDownloadRules.elapsedMinutes(startedAt: .infinity, now: 1000) == nil)
        #expect(CliDownloadRules.elapsedMinutes(startedAt: 1000, now: 1061) == 2)   // 61 s rounds up to 2 minutes
        #expect(CliDownloadRules.elapsedMinutes(startedAt: 1000, now: 1000) == 1)   // at least 1
    }

    @Test func onlyAReadThatCanSucceedLaterKeepsTheFollowGoing() {
        #expect(CliDownloadRules.transientRead(ApiError.noResponse))
        #expect(CliDownloadRules.transientRead(408))
        #expect(CliDownloadRules.transientRead(429))
        #expect(CliDownloadRules.transientRead(503))
        #expect(!CliDownloadRules.transientRead(401))
        #expect(!CliDownloadRules.transientRead(403))
        #expect(!CliDownloadRules.transientRead(404))
    }

    @Test func aRowWithoutDownloadHasNone() throws {
        #expect(try provider(#"{"name":"anthropic","display_name":"Claude"}"#).download == nil)
    }

    @Test func everyPickerAsksOncePerProviderPick() throws {
        let claude = try provider(#"{"name":"claude","configured":false,"download":{"state":"absent","can_manage":true}}"#)
        #expect(CliDownloadRules.askOnPick(before: "anthropic", after: "claude", claude))
        #expect(!CliDownloadRules.askOnPick(before: "claude", after: "claude", claude))   // a model change inside it asks nothing
        let other = try provider(#"{"name":"openai"}"#)
        #expect(!CliDownloadRules.askOnPick(before: "anthropic", after: "openai", other))
    }

    @Test func aCliThatIsAlreadyBoxedAboveIsNotBoxedAgain() {
        #expect(!CliDownloadRules.pickedBoxShown(shownBefore: ["claude"], picked: "claude"))
        #expect(CliDownloadRules.pickedBoxShown(shownBefore: ["claude"], picked: "agy"))
        #expect(!CliDownloadRules.pickedBoxShown(shownBefore: ["claude", "agy"], picked: "agy"))
    }

    @Test func aLateCancelIsSaidOnlyWhileReady() throws {
        #expect(CliDownloadRules.lateCancelShown(try dl(#""state":"ready","cancel_late":true"#)))
        #expect(!CliDownloadRules.lateCancelShown(try dl(#""state":"absent","cancel_late":true"#)))
        #expect(!CliDownloadRules.lateCancelShown(try dl(#""state":"ready","cancel_late":false"#)))
    }

    @Test func aFailedDeleteShowsTheReason() throws {
        #expect(CliDownloadRules.errorShown(try dl(#""state":"ready","error":"Could not remove.""#)) == "Could not remove.")
        #expect(CliDownloadRules.errorShown(try dl(#""state":"downloading","error":"x""#)) == nil)
        #expect(CliDownloadRules.warningShown(try dl(#""state":"absent","warning":"Left the sign-in.""#)) == "Left the sign-in.")
        #expect(CliDownloadRules.warningShown(try dl(#""state":"removing","warning":"x""#)) == nil)
    }

    @Test func theSignInCheckboxStartsOffEveryTime() {
        #expect(CliDownloadRules.loginDefault == false)
    }

    @Test func deleteQueryAddsLoginOnlyWhenTicked() {
        #expect(CliDownloadRules.deleteQuery(withLogin: true) == "?login=1")
        #expect(CliDownloadRules.deleteQuery(withLogin: false) == "")
    }

    @Test func unknownStatesEndTheFollow() throws {
        #expect(CliDownloadRules.finished(try dl(#""state":"weird""#)))
        #expect(CliDownloadRules.finished(try dl(#""state":"ready""#)))
        #expect(!CliDownloadRules.finished(try dl(#""state":"downloading""#)))
        #expect(!CliDownloadRules.finished(try dl(#""state":"removing""#)))
        #expect(CliDownloadRules.known.contains("absent"))
        #expect(!CliDownloadRules.known.contains("weird"))
    }
    @Test func theDialogShowsOnlyRealNumbers() throws {
        #expect(CliDownloadRules.confirmLines(try dl(#""state":"absent","can_manage":true"#)).isEmpty)
        #expect(CliDownloadRules.confirmLines(try dl(#""state":"absent","can_manage":true,"size":2390000000"#)) == [.size(2390000000)])
        #expect(CliDownloadRules.confirmLines(try dl(#""state":"absent","can_manage":true,"took":412.5"#)) == [.time(412.5)])
        #expect(CliDownloadRules.confirmLines(try dl(#""state":"absent","can_manage":true,"size":2390000000,"took":412.5"#))
                == [.size(2390000000), .time(412.5)])
        #expect(CliDownloadRules.confirmMinutes(412.5) == 7)
        #expect(CliDownloadRules.confirmMinutes(1) == 1)
    }

    @Test func aSidecarThatDoesNotAnswerShowsItsHintAlone() throws {
        func cli(_ fields: String) throws -> CliStatus { try JSONDecoder().decode(CliStatus.self, from: Data("{\(fields)}".utf8)) }
        let hint = "Not answering on your Kelo server right now."
        #expect(CliDownloadRules.hintOnly(try cli(#""installed":false,"installable":false,"remote":true,"hint":"\#(hint)""#)))
        #expect(!CliDownloadRules.hintOnly(try cli(#""installed":false,"installable":false,"remote":true,"hint":"" "#)))
        #expect(!CliDownloadRules.hintOnly(try cli(#""installed":false,"installable":false,"remote":false,"hint":"\#(hint)""#)))
        #expect(!CliDownloadRules.hintOnly(try cli(#""installed":true,"installable":false,"remote":true,"hint":"\#(hint)""#)))
    }

    @Test func anUnknownStepShowsTheFirstStepText() {
        #expect(CliDownloadRules.stepKey("mystery") == CliDownloadRules.stepKey("preparing"))   // an unknown step: the first step's text
        #expect(CliDownloadRules.stepKey("restarting") != CliDownloadRules.stepKey("preparing"))  // its own text (restart notice)
        #expect(CliDownloadRules.stepKey("building") != CliDownloadRules.stepKey("preparing"))
    }

    @Test func aFailedDownloadWithoutAReasonGetsTheAppsOwnLine() throws {
        #expect(CliDownloadRules.failedText(try dl(#""state":"failed","can_manage":true"#)) == nil)   // the box then says cli_download_failed
        #expect(CliDownloadRules.failedText(try dl(#""state":"failed","can_manage":true,"error":"The download did not finish (x)""#)) == "The download did not finish (x)")
    }
}
