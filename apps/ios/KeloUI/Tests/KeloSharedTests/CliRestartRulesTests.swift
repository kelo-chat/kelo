import Testing
import Foundation
import KeloCore
@testable import KeloShared

// The first download's restart notice (brief restart X-2 / X-3 / X-4): the pure rules, the same answers as Kotlin CliRestartRules.
@MainActor @Suite struct CliRestartRulesTests {
    private func download(restart: Bool = true, took: Double? = nil, state: String = "absent", step: String? = nil) -> CliDownload {
        CliDownload(state: state, step: step, canManage: true, took: took, restart: restart)
    }

    @Test func workLinesShowKindNameStateAndTheRunThatAsked() {
        let chat = WorkItem(kind: "chat", name: "Ana", state: "running")
        #expect(CliRestartRules.line(kind: "Chat reply", item: chat, state: "running since 10:00") == "Chat reply · Ana · running since 10:00")
        let approval = WorkItem(kind: "approval", name: "Pay", state: "waiting_owner", of: "Run 2")
        #expect(CliRestartRules.line(kind: "Approval card", item: approval, state: nil) == "Approval card · Pay (Run 2)")
        let unnamed = WorkItem(kind: "job", name: "", state: "starts")
        #expect(CliRestartRules.line(kind: "Background job", item: unnamed, state: "starts at 11:00") == "Background job · starts at 11:00")
        #expect(CliRestartRules.kindKey("approval") == R.string.cli_download_work_approval)
        #expect(CliRestartRules.stateKey("waiting_owner") == R.string.cli_download_work_waiting)
    }

    @Test func unknownKindsAndStatesAreLeftOut() {
        #expect(CliRestartRules.kindKey("mystery") == nil)
        #expect(CliRestartRules.stateKey("mystery") == nil)
        let item = WorkItem(kind: "mystery", name: "X", state: "mystery")
        #expect(CliRestartRules.line(kind: nil, item: item, state: nil) == "X")
    }

    @Test func anUnreadableWorkListSaysSoAndTheButtonSaysAnyway() {
        #expect(CliRestartRules.anyway(.unknown))
        #expect(CliRestartRules.anyway(.loaded([WorkItem(kind: "chat", name: "Ana", state: "running")])))
    }

    @Test func theButtonSaysAnywayOnlyWithWork() {
        #expect(!CliRestartRules.anyway(.notAsked))
        #expect(!CliRestartRules.anyway(.loaded([])))
    }

    @Test func theRestartingStepHasItsTextAndNoCancel() {
        #expect(CliDownloadRules.stepKey("restarting") == R.string.cli_download_step_restarting)
        #expect(!CliDownloadRules.cancelShown(download(state: "downloading", step: "restarting")))
        #expect(CliDownloadRules.cancelShown(download(state: "downloading", step: "building")))
    }

    @Test func aRestartAsksForTheWorkOnlyWhenTheServerSaysSo() {
        #expect(!CliRestartRules.asksWork(nil))
        #expect(!CliRestartRules.asksWork(download(restart: false)))
        #expect(CliRestartRules.asksWork(download(restart: true)))
    }

    @Test func theWindowIsTheMeasuredTimeInWholeSeconds() {
        #expect(CliRestartRules.window(download(took: 412.5)) == 412)
        #expect(CliRestartRules.window(download(took: nil)) == 0)
        #expect(CliRestartRules.workPath(download(took: 412.5)) == "/api/server-update/work?within=412")
    }
}
