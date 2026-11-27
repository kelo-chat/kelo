import SwiftUI
import KeloCore
import KeloShared

/// The connect panel of one service by its id, as the chat's connect card shows it: loads the connector, then its own panel
/// (Android ConnectPanel(id)). Loads again after the panel changed something and when the user comes back to the app.
public struct ChatConnectPanel: View {
    let service: String
    let onChanged: () -> Void
    /// The card asked to add another account of a connected service: the code form opens although one is connected.
    let addAccount: Bool
    /// The panel's own sign-in ended connected (the card's "Notify agent" waits for it while adding an account).
    let onSignedIn: () -> Void
    @Environment(AppModel.self) private var app
    @State private var tick = 0

    public init(service: String, onChanged: @escaping () -> Void, addAccount: Bool = false, onSignedIn: @escaping () -> Void = {}) {
        self.service = service; self.onChanged = onChanged; self.addAccount = addAccount; self.onSignedIn = onSignedIn
    }

    public var body: some View {
        if let api = app.api {
            Loaded(service: service, api: api, tick: $tick, onChanged: onChanged, addAccount: addAccount, onSignedIn: onSignedIn).id(ObjectIdentifier(api))
        }
    }

    private struct Loaded: View {
        let service: String
        let api: KeloApi
        @Binding var tick: Int
        let onChanged: () -> Void
        let addAccount: Bool
        let onSignedIn: () -> Void
        @State private var model: ConnectorInfoModel

        init(service: String, api: KeloApi, tick: Binding<Int>, onChanged: @escaping () -> Void, addAccount: Bool, onSignedIn: @escaping () -> Void) {
            self.service = service; self.api = api; self._tick = tick; self.onChanged = onChanged
            self.addAccount = addAccount; self.onSignedIn = onSignedIn
            _model = State(initialValue: ConnectorInfoModel(api: api, service: service))
        }

        var body: some View { content.reloadOnReturn("\(service)#\(tick)") { await model.load() } }

        @ViewBuilder private var content: some View {
            if let info = model.info {
                if info.connect != nil {
                    ConnectPanel(connector: info, api: api, onChanged: { tick += 1; onChanged() }, addAccount: addAccount, onSignedIn: onSignedIn)
                } else {
                    MutedText(info.status == "unsupported" ? info.description : L(R.string.connector_not_yet), small: true)
                }
            } else if model.missing {   // an id this server does not list: one line, never endless rows
                MutedText(L(R.string.connector_unsupported_note), small: true)
            } else if model.failed {
                ErrorText(L(R.string.connect_failed), small: true)
            } else {
                SkeletonRows(rows: 2)
            }
        }
    }

    /// What the shell puts in the environment for the chat.
    public static var builder: ChatConnectPanelBuilder {
        ChatConnectPanelBuilder({ id, changed in AnyView(ChatConnectPanel(service: id, onChanged: changed)) },
                                add: { id, changed, signedIn in AnyView(ChatConnectPanel(service: id, onChanged: changed, addAccount: true, onSignedIn: signedIn)) },
                                icon: { id, size in AnyView(ChatConnectorIcon(service: id, size: size)) })
    }
}

/// The service's tile for the chat's connect card title: the plug until its row is loaded.
struct ChatConnectorIcon: View {
    let service: String
    let size: CGFloat
    @Environment(AppModel.self) private var app

    var body: some View {
        if let api = app.api { Loaded(service: service, size: size, api: api).id(ObjectIdentifier(api)) }
    }

    private struct Loaded: View {
        let service: String
        let size: CGFloat
        @Environment(\.kelo) private var c
        @State private var model: ConnectorInfoModel

        init(service: String, size: CGFloat, api: KeloApi) {
            self.service = service; self.size = size
            _model = State(initialValue: ConnectorInfoModel(api: api, service: service))
        }

        var body: some View {
            Group {
                if let info = model.info { ConnectorTile(x: info, size: size) } else { KeloIconView(.plug, size: 20, tint: c.ink) }
            }
            .task(id: service) { await model.load() }
        }
    }
}
