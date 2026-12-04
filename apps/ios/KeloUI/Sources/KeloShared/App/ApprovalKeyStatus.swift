import Foundation
import KeloCore
import SwiftUI

/// What registering this phone's payment approval key came to, per server (the same URL key as `ApprovalRegistration.key`), and the one
/// line that says it. Set by the registration loop (`Background.swift`); read by the Devices page and the payment cards, always for the
/// server THAT screen talks to (never the last one the loop looked at).
@MainActor @Observable public final class ApprovalKeyStatus {
    public static let shared = ApprovalKeyStatus()

    public private(set) var states: [String: ApprovalKeyState] = [:]
    private var definiteKey: [String: String] = [:]   // server -> the key a definite answer was for

    public init() {}

    nonisolated public static func serverKey(_ baseUrl: String) -> String {
        var u = baseUrl.lowercased()
        while u.hasSuffix("/") { u.removeLast() }
        return u
    }

    public func set(_ state: ApprovalKeyState, for baseUrl: String, key: String? = nil) {
        let k = Self.serverKey(baseUrl)
        states[k] = state
        if let key, ApprovalKeyRegistrar.isDefinite(state) { definiteKey[k] = key } else { definiteKey[k] = nil }
    }

    /// Signed out, paired again, the key made again: what was said about this server is dropped.
    public func clear(_ baseUrl: String) {
        let k = Self.serverKey(baseUrl)
        states[k] = nil
        definiteKey[k] = nil
    }

    /// Whether a definite answer for this very key is already known (asking again would only give the same answer).
    public func stopsAsking(_ baseUrl: String, key: String) -> Bool { definiteKey[Self.serverKey(baseUrl)] == key }

    /// The line for this server (nil: nothing to say: unknown, registered, or a server too old to know approval keys).
    public func line(for baseUrl: String?) -> String? {
        guard let baseUrl, let state = states[Self.serverKey(baseUrl)] else { return nil }
        switch state {
        case .pairAgain: return L(R.string.approval_key_pair_again)
        case .refused: return L(R.string.approval_key_not_registered)
        case .unknown, .registered, .serverTooOld: return nil
        }
    }
}

/// The one line that says this phone's payment approval key could not be registered with the server the app talks to (Devices, an open
/// payment card, on the chat and the Work pages).
public struct ApprovalKeyLine: View {
    @Environment(AppModel.self) private var app
    public init() {}
    public var body: some View {
        if let text = ApprovalKeyStatus.shared.line(for: app.api?.baseUrl) { ErrorText(text, small: true) }
    }
}
