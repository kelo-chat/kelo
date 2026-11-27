import Foundation
import Testing
@testable import KeloCore

/// Several accounts of a code-connected service (Microsoft) against the server's answers (card A1), and a server from before
/// (Android DeviceAccountsTest).
@Suite struct DeviceAccountRulesTests {
    private func providers(_ json: String) throws -> [OAuthProvider] { try JSONDecoder().decode([OAuthProvider].self, from: Data(json.utf8)) }
    private func flow(_ json: String) throws -> OAuthFlow { try JSONDecoder().decode(OAuthFlow.self, from: Data(json.utf8)) }

    private let scopes = #"[{"id":"all","label":"Mail, calendar and contacts","detail":"d"},{"id":"read","label":"Read only","detail":"d"}]"#
    private var before: String { #"[{"id":"microsoft","item":"microsoft-api","name":"Microsoft","has_client_id":true,"connected":true,"account":"Microsoft · a@x.test","settings_url":"https://account.live.com/consent/Manage","help":[],"scopes":"# + scopes + #","granted_scope":"all"}]"# }
    private var now: String {
        #"[{"id":"microsoft","item":"microsoft-api","name":"Microsoft","has_client_id":true,"connected":true,"account":"Microsoft · a@x.test","settings_url":"https://account.live.com/consent/Manage","help":[],"scopes":"# + scopes + #","granted_scope":"all","multi":true,"web":false,"accounts":[{"item":"microsoft-api","name":"outlook","address":"a@x.test","granted_scope":"all","problem":false},{"item":"microsoft-api-2","name":"outlook-2","address":"b@corp.test","granted_scope":"read","problem":true},{"name":"broken","address":"c@x.test"}]},{"id":"github","item":"github","name":"GitHub","has_client_id":true,"connected":true,"account":"GitHub · octo","multi":false,"accounts":[{"item":"github","name":"github","address":"octo","granted_scope":"repo","problem":false}]}]"#
    }

    @Test func aServerFromBeforeSeveralAccountsGivesTheOneAccountPanel() throws {
        let p = try #require(try providers(before).first)
        #expect(!p.multi && p.accounts.isEmpty)
        #expect(!DeviceAccountRules.listMode(p))
        #expect(DeviceAccountRules.detailScope(p)?.id == "all")
        let f = try flow(#"{"id":"f1","provider":"microsoft","status":"connected","account":"a@x.test"}"#)
        #expect(f.item == "")
        #expect(DeviceAccountRules.flowNote(f, wanted: "") == nil)
    }

    @Test func everyMicrosoftAccountIsListedByItsAddressWithItsOwnPermission() throws {
        let list = try providers(now)
        let ms = list[0], gh = list[1]
        #expect(DeviceAccountRules.listMode(ms))
        let accounts = DeviceAccountRules.accounts(ms)
        #expect(accounts.map(\.item) == ["microsoft-api", "microsoft-api-2"])   // an entry without an item is left out
        #expect(accounts.map { DeviceAccountRules.title($0, service: ms.name) } == ["a@x.test", "b@corp.test"])
        #expect(accounts.map { DeviceAccountRules.scopeLabel(ms, $0) } == ["Mail, calendar and contacts", "Read only"])
        #expect(accounts.map(\.problem) == [false, true])
        #expect(DeviceAccountRules.detailScope(ms) == nil)
        #expect(!DeviceAccountRules.listMode(gh))   // GitHub keeps its one-account panel
    }

    @Test func anAccountWithoutAnAddressIsCalledByTheServiceNeverByItsItem() throws {
        #expect(DeviceAccountRules.title(OAuthAccount(item: "microsoft-api-2"), service: "Microsoft") == "Microsoft")
        #expect(DeviceAccountRules.scopeLabel(try providers(now)[0], OAuthAccount(item: "x", grantedScope: "unknown")) == nil)
    }

    @Test func theChatCardOffersNotifyOnlyAfterItsOwnSignInWhenAddingAnAccount() {
        #expect(DeviceAccountRules.notify(addAccount: false, signedIn: false))
        #expect(!DeviceAccountRules.notify(addAccount: true, signedIn: false))
        #expect(DeviceAccountRules.notify(addAccount: true, signedIn: true))
    }

    @Test func aSignInWithAnotherAccountOrAnAlreadyConnectedOneIsSaid() throws {
        let other = try flow(#"{"id":"f","status":"connected","account":"c@x.test","item":"microsoft-api-3","added":true,"other_account":true}"#)
        #expect(DeviceAccountRules.flowNote(other, wanted: "microsoft-api-2") == .otherAccount("c@x.test"))
        let renewed = try flow(#"{"id":"f","status":"connected","account":"a@x.test","item":"microsoft-api","added":false,"other_account":false}"#)
        #expect(DeviceAccountRules.flowNote(renewed, wanted: "") == .renewed("a@x.test"))
        #expect(DeviceAccountRules.flowNote(renewed, wanted: "microsoft-api") == nil)   // signing the same account in again says nothing
        let added = try flow(#"{"id":"f","status":"connected","account":"d@x.test","item":"microsoft-api-3","added":true}"#)
        #expect(DeviceAccountRules.flowNote(added, wanted: "") == nil)
        #expect(DeviceAccountRules.flowNote(try flow(#"{"id":"f","status":"denied","item":"x"}"#), wanted: "") == nil)
    }

    @Test func theDetailPagesOwnDisconnectIsNotOfferedWhenThePanelListsSeveralAccounts() throws {
        let list = try providers(now)
        let ms = list[0], gh = list[1]
        #expect(!DeviceAccountRules.headerDisconnect(connect: "device", via: "microsoft", device: ms))   // each account has its own
        #expect(!DeviceAccountRules.headerDisconnect(connect: "device", via: "microsoft", device: nil))  // not before it is read
        #expect(!DeviceAccountRules.headerDisconnect(connect: "device", via: "microsoft", device: gh))   // another provider's answer
        #expect(DeviceAccountRules.headerDisconnect(connect: "device", via: "github", device: gh))       // one account
        #expect(DeviceAccountRules.headerDisconnect(connect: "device", via: "microsoft", device: try providers(before)[0]))
        #expect(DeviceAccountRules.headerDisconnect(connect: "mcp", via: "linear", device: nil))         // other connectors keep it
    }

    @Test func onlyANewAccountCountsAsTheCardsSignIn() throws {
        #expect(DeviceAccountRules.addedAccount(try flow(#"{"id":"f","status":"connected","item":"microsoft-api-2","added":true}"#)))
        #expect(!DeviceAccountRules.addedAccount(try flow(#"{"id":"f","status":"connected","item":"microsoft-api","added":false}"#)))   // renewed
        #expect(!DeviceAccountRules.addedAccount(nil))
    }
}
