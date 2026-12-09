import SwiftUI
import WidgetKit

@main
struct PlainbookApp: App {
    var body: some Scene { WindowGroup { ConnectionView() } }
}

struct ConnectionView: View {
    @State private var instance = ""
    @State private var token = ""
    @State private var connected: WidgetConnection?
    @State private var snapshot: WidgetSnapshot?
    @State private var status = "Connect your Plainbook server"
    @State private var busy = false
    @State private var section = "safe"
    @Environment(\.openURL) private var openURL

    var body: some View {
        NavigationStack {
            Form {
                if let connection = connected {
                    Section("Connection") {
                        Text(connection.instance)
                        Text(status).foregroundStyle(.secondary)
                        Toggle("Show amounts and names", isOn: Binding(get: { connected?.showAmounts ?? false }, set: { visible in
                            var updated = connection
                            updated.showAmounts = visible
                            do {
                                try WidgetKeychain.save(updated)
                                connected = updated
                                WidgetCenter.shared.reloadAllTimelines()
                            } catch { status = "Privacy setting could not be saved" }
                        }))
                        Button("Refresh") { Task { await refresh(connection) } }.disabled(busy)
                        Button("Open Plainbook") {
                            if let base = connection.baseURL, var link = URLComponents(url: base, resolvingAgainstBaseURL: false) {
                                link.fragment = section == "recent" ? "/transactions" : section == "upcoming" ? "/recurring" : "/dashboard"
                                if let url = link.url { openURL(url) }
                            }
                        }
                        Button("Disconnect", role: .destructive) {
                            do {
                                try WidgetKeychain.remove()
                                connected = nil; snapshot = nil; token = ""; instance = ""
                                status = "Disconnected"
                                WidgetCenter.shared.reloadAllTimelines()
                            } catch { status = "Disconnect failed. Unlock and retry." }
                        }
                    }
                    if let snapshot {
                        Section("Safe to spend") {
                            Text(displayMoney(snapshot.safeToSpend.amountCents, currency: snapshot.safeToSpend.currency, visible: connection.showAmounts))
                                .monospacedDigit().privacySensitive()
                            if snapshot.safeToSpend.status != "available" { Text(unavailableMessage(snapshot.safeToSpend.reason)).foregroundStyle(.secondary) }
                            Text("As of \(snapshot.asOf)").font(.caption)
                        }
                        Section(section == "recent" ? "Recent transactions" : "Coming up") {
                            let rows = section == "recent" ? snapshot.recent.items : snapshot.upcoming.items
                            ForEach(rows) { row in
                                VStack(alignment: .leading) {
                                    Text(connection.showAmounts ? row.label ?? "Transaction" : "Transaction").lineLimit(1)
                                    Text("\(row.date) · \(displayMoney(row.amountCents, currency: row.currency, visible: connection.showAmounts))")
                                        .monospacedDigit().foregroundStyle(.secondary)
                                }.privacySensitive()
                            }
                            if rows.isEmpty { Text(section != "recent" && snapshot.upcoming.status != "available" ? unavailableMessage(snapshot.upcoming.reason) : "Nothing to show").foregroundStyle(.secondary) }
                        }
                    }
                } else {
                    Section("Connect") {
                        TextField("Server HTTPS address", text: $instance).textContentType(.URL).keyboardType(.URL)
                            .textInputAutocapitalization(.never).autocorrectionDisabled()
                        SecureField("Widget key", text: $token).textInputAutocapitalization(.never).autocorrectionDisabled()
                        Text("Use a read-only widget key from your server. Amounts start hidden.").font(.footnote)
                        Button("Connect") {
                            Task {
                                busy = true
                                defer { busy = false; token = "" }
                                let connection = WidgetConnection(instance: instance.trimmingCharacters(in: .whitespacesAndNewlines), token: token, showAmounts: false)
                                do {
                                    let value = try await WidgetClient.fetch(connection)
                                    try WidgetKeychain.save(connection)
                                    connected = connection; snapshot = value; status = "Updated"
                                    WidgetCenter.shared.reloadAllTimelines()
                                } catch { status = error.localizedDescription }
                            }
                        }.disabled(busy || instance.isEmpty || token.isEmpty)
                        Text(status).foregroundStyle(.secondary)
                    }
                }
            }
            .navigationTitle("Plainbook")
            .task {
                if let saved = try? WidgetKeychain.load() { connected = saved; await refresh(saved) }
            }
            .onOpenURL { url in
                guard url.scheme == "plainbook", url.host == "widget", url.query == nil, url.fragment == nil,
                      url.user == nil, url.password == nil, url.port == nil,
                      ["/safe", "/upcoming", "/recent"].contains(url.path) else { return }
                section = String(url.path.dropFirst())
            }
        }
    }

    @MainActor private func refresh(_ connection: WidgetConnection) async {
        busy = true
        defer { busy = false }
        do { snapshot = try await WidgetClient.fetch(connection); status = "Updated"; WidgetCenter.shared.reloadAllTimelines() }
        catch { snapshot = nil; status = error.localizedDescription }
    }
}
