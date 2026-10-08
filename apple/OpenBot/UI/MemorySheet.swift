import SwiftUI

/// What bots remember: one bot's private notes (/memories) and team memory (/memories/team).
struct MemorySheet: View {
    @Environment(AppModel.self) private var model
    @Environment(\.dismiss) private var dismiss
    let bot: Bot?            // nil = open on team memory only
    @State private var scope: String
    @State private var files: [MemoryFile] = []
    @State private var error: String?

    init(bot: Bot?) {
        self.bot = bot
        _scope = State(initialValue: bot?.id ?? "team")
    }

    var body: some View {
        NavigationStack {
            List {
                if bot != nil {
                    Picker("Memory", selection: $scope) {
                        Text("\(bot!.name)'s notes").tag(bot!.id)
                        Text("Team").tag("team")
                    }
                    .pickerStyle(.segmented)
                    .listRowBackground(Color.clear)
                }
                Section {
                    ForEach(files) { f in
                        NavigationLink(value: f.path) {
                            HStack {
                                Text(f.path).font(Theme.mono(13))
                                Spacer()
                                Text(f.size < 1024 ? "\(f.size) B" : String(format: "%.1f KB", Double(f.size) / 1024))
                                    .font(Theme.mono(11)).foregroundStyle(Theme.dim)
                            }
                        }
                    }
                    if files.isEmpty {
                        Text("No notes yet. Bots add notes here as they learn, or you can add one.").foregroundStyle(Theme.muted2)
                    }
                } footer: {
                    Text(scope == "team"
                         ? "Shared with every bot. Facts about you, your preferences and shared projects belong here."
                         : "Private to \(bot?.name ?? "this bot"): notes about its own role and work.")
                }
                if let error { Text(error).foregroundStyle(Theme.red) }
            }
            .navigationTitle("Memory")
            .navigationDestination(for: String.self) { path in
                MemoryEditor(scope: scope, path: path, isNew: path.isEmpty) { Task { await load() } }
            }
            .toolbar {
                ToolbarItem(placement: .cancellationAction) { Button("Done") { dismiss() } }
                ToolbarItem(placement: .primaryAction) {
                    NavigationLink(value: "") { Label("New note", systemImage: "square.and.pencil") }
                }
            }
            .task(id: scope) { await load() }
            .refreshable { await load() }
        }
        .macMinSize(width: 560, height: 460)
    }

    private func load() async {
        do { files = try await model.memoryFiles(scope); error = nil }
        catch { self.error = error.localizedDescription }
    }
}

struct MemoryEditor: View {
    @Environment(AppModel.self) private var model
    @Environment(\.dismiss) private var dismiss
    let scope: String
    let path: String
    let isNew: Bool
    let onChange: () -> Void
    @State private var name = ""
    @State private var text = ""
    @State private var loaded = ""
    @State private var status: String?
    @State private var confirmDelete = false

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            if isNew {
                TextField("File name, e.g. preferences.md", text: $name).textFieldStyle(.roundedBorder)
                    .autocorrectionDisabled()
                    #if os(iOS)
                    .textInputAutocapitalization(.never)
                    #endif
            }
            TextEditor(text: $text)
                .font(Theme.mono(13))
                .scrollContentBackground(.hidden)
                .padding(8)
                .background(Theme.bg, in: RoundedRectangle(cornerRadius: 8))
                .overlay(RoundedRectangle(cornerRadius: 8).stroke(Theme.line3))
            if let status { Text(status).font(.caption).foregroundStyle(status == "Saved" ? Theme.green : Theme.red) }
        }
        .padding()
        .navigationTitle(isNew ? "New note" : path)
        .toolbar {
            ToolbarItem(placement: .confirmationAction) {
                Button("Save") { Task { await save() } }
                    .disabled((isNew && name.trimmingCharacters(in: .whitespaces).isEmpty) || (!isNew && text == loaded))
            }
            if !isNew {
                ToolbarItem(placement: .destructiveAction) {
                    Button("Delete", role: .destructive) { confirmDelete = true }
                }
            }
        }
        .confirmationDialog("Delete \(path)? Bots will forget it.", isPresented: $confirmDelete, titleVisibility: .visible) {
            Button("Delete", role: .destructive) { Task { await delete() } }
        }
        .task {
            guard !isNew else { return }
            do { text = try await model.memoryRead(scope, path); loaded = text }
            catch { status = error.localizedDescription }
        }
    }

    private func save() async {
        let target = isNew ? name.trimmingCharacters(in: .whitespaces) : path
        do {
            try await model.memoryWrite(scope, target, text)
            loaded = text; status = "Saved"; onChange()
            if isNew { dismiss() }
        } catch { status = error.localizedDescription }
    }

    private func delete() async {
        do { try await model.memoryDelete(scope, path); onChange(); dismiss() }
        catch { status = error.localizedDescription }
    }
}
