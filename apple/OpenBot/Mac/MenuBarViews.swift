#if os(macOS)
import AppKit
import SwiftUI

/// The menu bar panel: server status and control, "needs you" items, pairing, quit.
struct MenuBarContent: View {
    @Environment(AppModel.self) private var model
    @Environment(ServerController.self) private var server
    @Environment(\.openWindow) private var openWindow

    var body: some View {
        @Bindable var server = server
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 8) {
                StatusDot(color: server.running ? Theme.green : Theme.red, size: 8)
                Text(server.running ? "Server running" : "Server stopped").font(.headline)
                Spacer()
                if model.needsYouCount > 0 { CountBadge(n: model.needsYouCount) }
            }
            Text(server.statusLine).font(Theme.mono(11)).foregroundStyle(.secondary).lineLimit(2)
            HStack {
                Button(server.running ? "Restart" : "Start server") {
                    Task { server.running ? await server.restart() : await server.start(); await model.connect() }
                }
                if server.running { Button("Stop") { Task { await server.stop() } } }
                if server.busy { ProgressView().controlSize(.small) }
            }
            .disabled(server.busy || !server.scriptFound)
            Toggle("Allow iPhone on this Wi-Fi", isOn: $server.allowLAN)
                .onChange(of: server.allowLAN) { if server.running { Task { await server.restart(); await model.connect() } } }
                .help("Listens on your network (needs the access token). Off = this Mac only.")
            if !server.lastOutput.isEmpty && !server.running {
                Text(server.lastOutput).font(Theme.mono(10.5)).foregroundStyle(Theme.red).lineLimit(4)
            }

            let waiting = model.sidebar.bots.filter { ($0.pending ?? 0) > 0 }
            let waitingGroups = model.sidebar.groups.filter { $0.pending > 0 }
            if !waiting.isEmpty || !waitingGroups.isEmpty {
                Divider()
                SectionLabel(text: "Needs you")
                ForEach(waiting) { b in
                    Button { show(.bot(b.id)) } label: { Label("\(b.name) · \(b.pending ?? 0)", systemImage: "exclamationmark.circle") }
                }
                ForEach(waitingGroups) { g in
                    Button { show(.group(g.id)) } label: { Label("\(g.name) · \(g.pending)", systemImage: "exclamationmark.circle") }
                }
            }
            Divider()
            Button("Open Open Bot") { show(nil) }
            Button("Pair iPhone…") { openWindow(id: "pairing"); NSApp.activate(ignoringOtherApps: true) }
            Button("Quit Open Bot") { NSApp.terminate(nil) }
        }
        .buttonStyle(.borderless)
        .padding(14)
        .frame(width: 300)
        .task {
            await server.refresh()
            while !Task.isCancelled {
                try? await Task.sleep(for: .seconds(10))
                await server.refresh()
            }
        }
    }

    private func show(_ s: Selection?) {
        if let s { model.selection = s }
        openWindow(id: "main")
        NSApp.activate(ignoringOtherApps: true)
    }
}

/// Shows what the iPhone app needs: the server address on your Wi-Fi and the access token.
struct PairingView: View {
    @Environment(AppModel.self) private var model
    @Environment(ServerController.self) private var server
    @State private var pairing: Pairing?
    @State private var reveal = false
    @State private var copied = ""

    var body: some View {
        Form {
            if let p = pairing {
                Section("1. Same Wi-Fi") {
                    if p.lanEnabled {
                        Label("The server is reachable on your network.", systemImage: "checkmark.circle").foregroundStyle(Theme.green)
                    } else {
                        Label("The server only listens to this Mac.", systemImage: "exclamationmark.triangle").foregroundStyle(Theme.amber)
                        Button("Allow iPhone on this Wi-Fi") {
                            server.allowLAN = true
                            Task { await server.restart(); await model.connect(); pairing = await model.pairing() }
                        }
                    }
                }
                Section("2. In the iPhone app, enter") {
                    ForEach(p.urls, id: \.self) { u in copyRow("Server address", u) }
                    if p.urls.isEmpty { Text("Couldn't find this Mac's Wi-Fi address.").foregroundStyle(.secondary) }
                    copyRow("Access token", p.token, secret: true)
                }
                if let fp = p.certSha256 {
                    Section {
                        Text(fp).font(Theme.mono(11)).textSelection(.enabled)
                    } header: { Text("3. Check the certificate") } footer: {
                        Text("The iPhone talks to this Mac over HTTPS. After connecting, it shows this fingerprint under Settings → Server certificate; it should be identical.")
                    }
                }
                Section {
                    Text("Keep the token private: anyone on your Wi-Fi with it can control your bots. To change it, delete data/access_token in the project folder and restart the server.")
                        .font(.caption).foregroundStyle(.secondary)
                }
            } else {
                Text("Start the server to see pairing details.").foregroundStyle(.secondary)
            }
        }
        .formStyle(.grouped)
        .frame(width: 480, height: 480)
        .task { pairing = await model.pairing() }
    }

    @ViewBuilder private func copyRow(_ label: String, _ value: String, secret: Bool = false) -> some View {
        LabeledContent(label) {
            HStack {
                Text(secret && !reveal ? String(repeating: "•", count: 16) : value).font(Theme.mono(12)).textSelection(.enabled)
                if secret { Button(reveal ? "Hide" : "Show") { reveal.toggle() } }
                Button(copied == label ? "Copied" : "Copy") {
                    NSPasteboard.general.clearContents(); NSPasteboard.general.setString(value, forType: .string); copied = label
                }
            }
        }
    }
}

/// Settings window (⌘,): where the server lives and how it listens.
struct ServerSettingsView: View {
    @Environment(AppModel.self) private var model
    @Environment(ServerController.self) private var server
    var body: some View {
        @Bindable var server = server
        @Bindable var model = model
        Form {
            Section("Server") {
                TextField("Project folder", text: $server.projectPath)
                Text(server.scriptFound ? "Found run.sh" : "run.sh not found in that folder")
                    .font(.caption).foregroundStyle(server.scriptFound ? Theme.green : Theme.red)
                Toggle("Allow iPhone on this Wi-Fi", isOn: $server.allowLAN)
                Text("Takes effect when the server restarts.").font(.caption).foregroundStyle(.secondary)
            }
            Section("This app connects to") {
                TextField("Server address", text: $model.serverURL)
                Button("Reconnect") { Task { await model.connect() } }
            }
        }
        .formStyle(.grouped)
        .frame(width: 460, height: 320)
    }
}
#endif
