import SwiftUI

/// Website logins and keys bots can use without seeing them. Passwords go to the server (over
/// HTTPS when off the Mac) and into the Mac's Keychain; they are never shown again.
struct SecretsSheet: View {
    @Environment(AppModel.self) private var model
    @Environment(\.dismiss) private var dismiss
    @State private var list = SecretList(backend: "", secrets: [])
    @State private var error: String?

    var body: some View {
        NavigationStack {
            List {
                Section {
                    ForEach(list.secrets) { s in
                        NavigationLink(value: s) {
                            VStack(alignment: .leading, spacing: 3) {
                                HStack {
                                    Text(s.name).font(Theme.mono(13))
                                    Spacer()
                                    if !s.valueSet { Text("no value").font(.caption).foregroundStyle(Theme.red) }
                                    else { Text("\(s.botIds.count) \(s.botIds.count == 1 ? "bot" : "bots")").font(Theme.mono(11)).foregroundStyle(Theme.dim) }
                                }
                                Text(s.domains.isEmpty ? (s.description.isEmpty ? "Key for commands" : s.description)
                                                       : s.domains.joined(separator: ", ") + (s.username.isEmpty ? "" : " · \(s.username)"))
                                    .font(.caption).foregroundStyle(Theme.muted2).lineLimit(1)
                            }
                        }
                    }
                    if list.secrets.isEmpty {
                        Text("No logins yet. Add a website login and tick the bots that may sign in with it.").foregroundStyle(Theme.muted2)
                    }
                } footer: {
                    Text("Bots sign in by typing {{NAME.password}} into a login form in their browser. Open Bot fills in the real password only on that login's website, and bots never see it.")
                }
                if let error { Text(error).foregroundStyle(Theme.red) }
            }
            .navigationTitle("Logins & keys")
            .navigationDestination(for: Secret.self) { s in SecretEditor(secret: s) { Task { await load() } } }
            .navigationDestination(for: String.self) { _ in SecretEditor(secret: nil) { Task { await load() } } }
            .toolbar {
                ToolbarItem(placement: .cancellationAction) { Button("Done") { dismiss() } }
                ToolbarItem(placement: .primaryAction) {
                    NavigationLink(value: "new") { Label("Add login", systemImage: "plus") }
                }
            }
            .task { await load() }
            .refreshable { await load() }
        }
        .macMinSize(width: 560, height: 480)
    }

    private func load() async {
        do { list = try await model.secrets(); error = nil }
        catch { self.error = error.localizedDescription }
    }
}

struct SecretEditor: View {
    @Environment(AppModel.self) private var model
    @Environment(\.dismiss) private var dismiss
    let secret: Secret?
    let onChange: () -> Void
    @State private var name = ""
    @State private var website = ""
    @State private var username = ""
    @State private var password = ""
    @State private var note = ""
    @State private var bots: Set<String> = []
    @State private var status: String?
    @State private var saving = false
    @State private var confirmDelete = false

    private var isLogin: Bool { !website.trimmingCharacters(in: .whitespaces).isEmpty }

    var body: some View {
        Form {
            Section {
                TextField("Name, e.g. GITHUB", text: Binding(get: { name }, set: { name = Self.envName($0) }))
                    .font(Theme.mono(14)).autocorrectionDisabled()
                    #if os(iOS)
                    .textInputAutocapitalization(.characters)
                    #endif
                TextField("Website, e.g. github.com", text: $website).plain()
                TextField("Username or email", text: $username).plain()
                SecureField(secret?.valueSet == true ? "Password (saved, type to replace)" : (isLogin ? "Password" : "Key or token"), text: $password)
                TextField("What it's for (optional)", text: $note)
            } footer: {
                Text(isLogin
                     ? "Bots type {{\(name.isEmpty ? "NAME" : name).password}} into the login form; it's filled in only on \(website) and its subdomains. Leave Website empty for an API key used in commands."
                     : "Without a website this is a key for commands ($\(name.isEmpty ? "NAME" : name)); each such command asks you first.")
            }
            Section("Bots that may use it") {
                ForEach(model.sidebar.bots) { b in
                    Toggle(isOn: Binding(get: { bots.contains(b.id) }, set: { on in if on { bots.insert(b.id) } else { bots.remove(b.id) } })) {
                        HStack(spacing: 8) { Tile(name: b.name, size: 22, radius: 6, font: 8.5); Text(b.name) }
                    }
                }
            }
            if let status { Text(status).foregroundStyle(status == "Saved" ? Theme.green : Theme.red) }
        }
        .formStyle(.grouped)
        .navigationTitle(secret?.name ?? "New login")
        .toolbar {
            ToolbarItem(placement: .confirmationAction) {
                Button("Save") { Task { await save() } }
                    .disabled(saving || name.isEmpty || (secret == nil && password.isEmpty))
            }
            if secret != nil {
                ToolbarItem(placement: .destructiveAction) {
                    Button("Delete", role: .destructive) { confirmDelete = true }
                }
            }
        }
        .confirmationDialog("Delete \(secret?.name ?? "")? Bots can no longer use it.", isPresented: $confirmDelete, titleVisibility: .visible) {
            Button("Delete", role: .destructive) { Task { await delete() } }
        }
        .onAppear {
            guard let s = secret else { return }
            name = s.name; website = s.domains.joined(separator: ", "); username = s.username
            note = s.description; bots = Set(s.botIds)
        }
    }

    /// Names are environment-variable names: capitals, digits and _.
    static func envName(_ raw: String) -> String {
        String(raw.uppercased().map { $0.isASCII && ($0.isLetter || $0.isNumber) ? $0 : "_" })
    }

    private func save() async {
        saving = true; defer { saving = false }
        var fields: [String: Any] = [
            "name": name, "description": note, "username": username,
            "domains": website.split(whereSeparator: { $0 == "," || $0 == " " }).map(String.init),
            "bot_ids": model.sidebar.bots.map(\.id).filter(bots.contains),
        ]
        if !password.isEmpty { fields["value"] = password }
        do {
            try await model.saveSecret(id: secret?.id, fields: fields)
            password = ""; status = "Saved"; onChange()
            if secret == nil { dismiss() }
        } catch { status = error.localizedDescription }
    }

    private func delete() async {
        guard let s = secret else { return }
        do { try await model.deleteSecret(s.id); onChange(); dismiss() }
        catch { status = error.localizedDescription }
    }
}

private extension View {
    /// No autocorrect or auto-capitals: for domains and usernames.
    func plain() -> some View {
        self.autocorrectionDisabled()
            #if os(iOS)
            .textInputAutocapitalization(.never)
            #endif
    }
}
