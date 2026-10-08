import SwiftUI

private let presets: [(String, String)] = [
    ("Scout", "Researcher: searches the web and reads sources, then returns concise findings with links."),
    ("Inbox", "Inbox triage: sorts incoming requests, drafts replies, and flags anything that needs the user."),
    ("Builder", "Engineer: writes and runs code and scripts in its workspace and reports results with file paths."),
    ("Ops", "Operations: keeps checklists, tracks follow-ups, and runs recurring routines."),
]

struct NewBotSheet: View {
    @Environment(AppModel.self) private var model
    @Environment(\.dismiss) private var dismiss
    @State private var name = ""
    @State private var role = ""
    @State private var modelId = ""
    @State private var error: String?

    var body: some View {
        NavigationStack {
            Form {
                Section {
                    TextField("Name, e.g. Scout", text: $name)
                    TextField("Role: what this bot is for", text: $role, axis: .vertical).lineLimit(2...5)
                    Picker("Model", selection: $modelId) {
                        Text("Default (\(model.catalog.label(model.catalog.defaultModel)))").tag("")
                        ForEach(model.catalog.models) { Text($0.label).tag($0.id) }
                    }
                }
                Section("Presets") {
                    ForEach(presets, id: \.0) { p in
                        Button { name = p.0; role = p.1 } label: {
                            VStack(alignment: .leading, spacing: 2) { Text(p.0); Text(p.1).font(.caption).foregroundStyle(.secondary) }
                        }
                    }
                }
                if let error { Text(error).foregroundStyle(Theme.red) }
            }
            .formStyle(.grouped)
            .navigationTitle("New specialist")
            .toolbar {
                ToolbarItem(placement: .cancellationAction) { Button("Cancel") { dismiss() } }
                ToolbarItem(placement: .confirmationAction) {
                    Button("Create") {
                        Task {
                            do { try await model.createBot(name: name, role: role, model: modelId); dismiss() }
                            catch { self.error = error.localizedDescription }
                        }
                    }.disabled(name.trimmingCharacters(in: .whitespaces).isEmpty)
                }
            }
        }
        .macMinSize(width: 420, height: 440)
    }
}

struct NewGroupSheet: View {
    @Environment(AppModel.self) private var model
    @Environment(\.dismiss) private var dismiss
    @State private var name = ""
    @State private var picked: Set<String> = []
    @State private var error: String?

    var body: some View {
        NavigationStack {
            Form {
                TextField("Group name, e.g. Launch crew", text: $name)
                Section("Bots (pick at least two)") {
                    ForEach(model.sidebar.bots) { b in
                        Toggle(isOn: Binding(get: { picked.contains(b.id) }, set: { on in if on { picked.insert(b.id) } else { picked.remove(b.id) } })) {
                            HStack(spacing: 8) { Tile(name: b.name, size: 22, radius: 6, font: 8.5); Text(b.name); if b.isMain { TagLabel(text: "MAIN") } }
                        }
                    }
                }
                if let error { Text(error).foregroundStyle(Theme.red) }
            }
            .formStyle(.grouped)
            .navigationTitle("New group chat")
            .toolbar {
                ToolbarItem(placement: .cancellationAction) { Button("Cancel") { dismiss() } }
                ToolbarItem(placement: .confirmationAction) {
                    Button("Create") {
                        Task {
                            let ordered = model.sidebar.bots.map(\.id).filter(picked.contains)
                            do { try await model.createGroup(name: name, botIds: ordered); dismiss() }
                            catch { self.error = error.localizedDescription }
                        }
                    }.disabled(name.trimmingCharacters(in: .whitespaces).isEmpty || picked.count < 2)
                }
            }
            .onAppear { if let m = model.mainBot { picked.insert(m.id) } }
        }
        .macMinSize(width: 420, height: 400)
    }
}

struct EditBotSheet: View {
    @Environment(AppModel.self) private var model
    @Environment(\.dismiss) private var dismiss
    let bot: Bot
    @State private var name = ""
    @State private var role = ""
    @State private var error: String?

    var body: some View {
        NavigationStack {
            Form {
                TextField("Name", text: $name)
                TextField("Role", text: $role, axis: .vertical).lineLimit(2...6)
                #if os(iOS)
                Section("Behavior") {
                    Picker("Autonomy", selection: Binding(get: { bot.autonomy }, set: { v in Task { try? await model.patchBot(["autonomy": v]) } })) {
                        Text("Ask first").tag("supervised"); Text("Auto").tag("autonomous")
                    }.pickerStyle(.segmented)
                    if !bot.isMain { Button("Make main bot") { Task { try? await model.patchBot(["is_main": true]); dismiss() } } }
                }
                #endif
                if let error { Text(error).foregroundStyle(Theme.red) }
            }
            .formStyle(.grouped)
            .navigationTitle("Edit \(bot.name)")
            .toolbar {
                ToolbarItem(placement: .cancellationAction) { Button("Cancel") { dismiss() } }
                ToolbarItem(placement: .confirmationAction) {
                    Button("Save") {
                        Task {
                            do { try await model.patchBot(["name": name, "role": role]); dismiss() }
                            catch { self.error = error.localizedDescription }
                        }
                    }
                }
            }
            .onAppear { name = bot.name; role = bot.role }
        }
        .macMinSize(width: 420, height: 300)
    }
}

/// Server address + access token. On this Mac the defaults just work (no token needed);
/// the iPhone needs the address and token shown in the Mac app's pairing screen.
struct ConnectView: View {
    @Environment(AppModel.self) private var model
    @Environment(\.dismiss) private var dismiss
    var asSheet = false

    var body: some View {
        @Bindable var model = model
        let form = Form {
            Section {
                TextField("https://192.168.4.40:8743", text: $model.serverURL)
                    .autocorrectionDisabled()
                    #if os(iOS)
                    .textInputAutocapitalization(.never).keyboardType(.URL)
                    #endif
                SecureField("Access token (not needed on this Mac)", text: $model.token)
            } header: { Text("Open Bot server") } footer: {
                Text("On your Mac, open Open Bot → menu bar → Pair iPhone to see the address and token. Your Mac and iPhone must be on the same Wi-Fi, with \"Allow iPhone on this Wi-Fi\" turned on.")
            }
            if let fp = CertPinner.pinned {
                Section {
                    Text(fp).font(Theme.mono(11)).textSelection(.enabled)
                    Button("Forget certificate", role: .destructive) { CertPinner.forget() }
                } header: { Text("Server certificate") } footer: {
                    Text("The connection is encrypted. This should match the certificate fingerprint in your Mac's Pair iPhone window.")
                }
            }
            if let err = model.connectionError { Text(err).foregroundStyle(Theme.red) }
            Button {
                Task { await model.connect(); if model.connected && asSheet { dismiss() } }
            } label: {
                HStack { if model.connecting { ProgressView().controlSize(.small) }; Text(model.connected ? "Reconnect" : "Connect") }
            }.disabled(model.connecting)
            if model.connected, let h = model.health {
                LabeledContent("Status", value: "Connected · \(h.model) · \(h.authMode)")
            }
        }.formStyle(.grouped)

        if asSheet {
            NavigationStack { form.navigationTitle("Connection").toolbar { ToolbarItem(placement: .cancellationAction) { Button("Done") { dismiss() } } } }
                .macMinSize(width: 440, height: 360)
        } else {
            VStack(spacing: 18) {
                HStack(spacing: 10) { StatusDot(color: Theme.green, size: 8); Text("Open Bot").font(.system(size: 22, weight: .bold)) }
                    .padding(.top, 40)
                form.frame(maxWidth: 520)
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
            .background(Theme.bg)
        }
    }
}

struct RootView: View {
    @Environment(AppModel.self) private var model
    var body: some View {
        Group {
            if model.connected {
                NavigationSplitView {
                    SidebarView()
                } detail: {
                    switch model.selection {
                    case .bot: BotChatView()
                    case .group: GroupChatView()
                    case nil:
                        Text("Pick a bot or group").foregroundStyle(Theme.dim).frame(maxWidth: .infinity, maxHeight: .infinity).background(Theme.bg)
                    }
                }
            } else {
                ConnectView()
            }
        }
        .sheet(item: Binding(get: { model.memoryRequest }, set: { model.memoryRequest = $0 })) { req in
            MemorySheet(bot: model.sidebar.bots.first { $0.id == req.id })
        }
        .sheet(isPresented: Binding(get: { model.secretsOpen }, set: { model.secretsOpen = $0 })) { SecretsSheet() }
        .preferredColorScheme(.dark)
        .tint(Theme.amber)
        .task {
            if !model.connected && !model.connecting && !model.serverURL.isEmpty { await model.connect() }
            // Launch argument for opening a screen directly (used for simulator checks):
            //   -OpenBotOpen main | bot/<id> | group/<id>
            let args = ProcessInfo.processInfo.arguments
            if let i = args.firstIndex(of: "-OpenBotOpen"), i + 1 < args.count, let url = URL(string: "openbot://" + args[i + 1]) {
                model.open(url: url)
            }
        }
        .onOpenURL { url in
            Task {
                if !model.connected { await model.connect() }
                model.open(url: url)
            }
        }
    }
}
