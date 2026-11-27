import SwiftUI
import Observation
import KeloCore
import KeloShared

/// The 커넥터 tab's data (Android ConnectorsViewModel): the list kept from last time shows at once and is refreshed in place. A newer
/// read cancels the older one, so an old answer never covers a newer one. Also what a connector's page does to the list: disconnect.
@MainActor @Observable
final class ConnectorsModel {
    var state = ConnectorsState()
    @ObservationIgnored private let api: KeloApi
    @ObservationIgnored private let cache: ScreenCache
    @ObservationIgnored private var loading: Task<Void, Never>?
    @ObservationIgnored private var warmed = false
    @ObservationIgnored let jobs = Jobs()

    init(api: KeloApi, cache: ScreenCache) { self.api = api; self.cache = cache }

    /// The kept list (screen cache) before the first refresh.
    func warm() {
        guard !warmed else { return }
        warmed = true
        if let kept: [ConnectorInfo] = cache.get("connectors") { state.list = kept; state.loaded = true }
    }

    /// GET /api/connectors (and the keychain's items) again: on start, on returning to the app, after a panel changed something.
    func reload() { jobs.run { [self] in await load() } }

    func load() async {
        loading?.cancel()
        let task = Task { @MainActor [self] in
            do {
                async let creds = try? api.credentials()
                let l = try await api.connectorList()
                let c = await creds
                guard !Task.isCancelled else { return }
                cache.put("connectors", l)
                state.loaded(l, creds: c)
            } catch {
                guard !Task.isCancelled else { return }
                state.failedToLoad()
            }
        }
        loading = task
        await task.value
    }

    /// The question "also forget its data?" after a disconnect that left some (the connector page shows it).
    var forget: ForgetAsk?

    /// A stored connection removed (the "reconnect" card's link); the list is read again. When the answer says data is left, it is asked about.
    func disconnect(item: String, name: String) {
        jobs.run { [self] in
            if let ask = await ForgetRules.disconnect(api, item: item, name: name) { forget = ask }
            await load()
        }
    }
}

/// One connected service's permission (GET /api/oauth/providers: its `granted_scope` among its `scopes`); nothing when not known.
/// None for a service with several accounts: each account's block in the panel says its own.
@MainActor @Observable
final class DeviceScopesModel {
    private(set) var granted: OAuthScope?
    /// The service's provider row, once read (the detail page's header "Disconnect" waits for it).
    private(set) var device: OAuthProvider?
    @ObservationIgnored private let api: KeloApi

    init(api: KeloApi) { self.api = api }

    func load(provider: String) async {
        guard let l = try? await api.oauthProviders(), !Task.isCancelled else { return }
        let p = l.first { $0.id == provider }
        device = p
        granted = DeviceAccountRules.detailScope(p)
    }
}

/// The connect card in the chat and its icon: one connector's row by id, read again after a change and on returning to the app.
@MainActor @Observable
final class ConnectorInfoModel {
    private(set) var info: ConnectorInfo?
    /// The server's list came back without this id; `failed`: the list could not be read. Either one is said in one line (Android ConnectPanel).
    private(set) var missing = false
    private(set) var failed = false
    @ObservationIgnored private let api: KeloApi
    @ObservationIgnored private let service: String
    @ObservationIgnored private var loading: Task<Void, Never>?

    init(api: KeloApi, service: String) { self.api = api; self.service = service }

    func load() async {
        loading?.cancel()
        let task = Task { @MainActor [self] in
            let l: [ConnectorInfo]
            do { l = try await api.connectorList() } catch {
                if !Task.isCancelled { failed = true }
                return
            }
            guard !Task.isCancelled else { return }
            failed = false
            info = l.first { $0.id == service }
            missing = info == nil
        }
        loading = task
        await task.value
    }
}
