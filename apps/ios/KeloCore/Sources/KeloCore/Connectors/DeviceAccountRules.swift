import Foundation

/// A line after a sign-in ended connected on a service with several accounts (Android connectors/DeviceAccounts.kt `FlowNote`); the
/// value is the address signed in with.
public enum FlowNote: Equatable, Sendable {
    /// Signing one account in again was done with another account: that one was added as a new account.
    case otherAccount(String)
    /// "Add another account" was done with an account that is already connected: only its sign-in was renewed.
    case renewed(String)
}

/// Several accounts of one code-connected service (Microsoft; server microsoft_accounts.py), apart from the UI. The same rules as
/// Android `DeviceAccountRules` (connectors/DeviceAccounts.kt). A server from before several accounts sends no `multi` / `accounts`:
/// every rule then gives today's one-account panel. The panel's steps are `DevicePanelStep` (KeloConnectors).
public enum DeviceAccountRules {
    /// The accounts to list: only for a service with several, entries without an item left out.
    public static func accounts(_ p: OAuthProvider) -> [OAuthAccount] { p.multi ? p.accounts.filter { !$0.item.isEmpty } : [] }

    /// The panel lists accounts (one block each) instead of the one-account "connected" block.
    public static func listMode(_ p: OAuthProvider) -> Bool { p.connected && !accounts(p).isEmpty }

    /// This attempt added an account (a NEW one: a sign-in that only renewed a connected account is not it).
    public static func addedAccount(_ flow: OAuthFlow?) -> Bool { flow?.status == "connected" && flow?.added == true }

    /// The chat card's "Notify agent": when the card was asked to add another account, only once its own sign-in ended connected.
    public static func notify(addAccount: Bool, signedIn: Bool) -> Bool { !addAccount || signedIn }

    /// The line after a sign-in (`wanted`: the account it signed in again, "" when adding); nil when there is nothing to say.
    public static func flowNote(_ flow: OAuthFlow?, wanted: String) -> FlowNote? {
        guard let flow, flow.status == "connected", !flow.item.isEmpty else { return nil }   // an older server says nothing about it
        if flow.otherAccount { return .otherAccount(flow.account) }
        if wanted.isEmpty && !flow.added { return .renewed(flow.account) }
        return nil
    }

    /// An account's title: its address; the service's name when the server knows none (never the vault item).
    public static func title(_ a: OAuthAccount, service: String) -> String {
        a.address.trimmingCharacters(in: .whitespaces).isEmpty ? service : a.address
    }

    /// The permission an account was given, in the server's words; nil when not known.
    public static func scopeLabel(_ p: OAuthProvider, _ a: OAuthAccount) -> String? {
        guard let label = p.scopes.first(where: { $0.id == a.grantedScope })?.label, !label.isEmpty else { return nil }
        return label
    }

    /// The detail page's one "Permissions" fact: none for a service with several accounts (each account's block says its own).
    public static func detailScope(_ p: OAuthProvider?) -> OAuthScope? { p?.multi == true ? nil : ConnectorRules.grantedScope(p) }

    /// The detail page's own "Disconnect" under a broken connection. Never for a service whose panel lists several accounts (each account
    /// there has its own disconnect naming its address); for a device connector (`connect` "device") only once its provider (`device`, the
    /// one with id `via`) is read. Every other connector keeps it.
    public static func headerDisconnect(connect: String?, via: String, device: OAuthProvider?) -> Bool {
        guard connect == "device" else { return true }
        guard let device, device.id == via else { return false }
        return !listMode(device)
    }
}
