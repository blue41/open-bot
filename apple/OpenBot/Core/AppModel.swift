import Foundation
import Observation
import UserNotifications

struct LiveState: Hashable {
    var name: String
    var text = ""
    var thought = ""
    var tools: [String] = []
}

struct Notice: Identifiable, Hashable {
    let id = UUID()
    var text: String
    var error: Bool
}

/// App state. The server is the source of truth; this mirrors the web UI's event handling
/// (channels 'bot:<id>', 'group:<id>', 'sidebar') and only adds display folding.
@MainActor @Observable
final class AppModel {
    // connection
    var serverURL: String { didSet { UserDefaults.standard.set(serverURL, forKey: "serverURL") } }
    var token: String { didSet { Keychain.set(token, for: "token") } }
    var connected = false
    var connecting = false
    var connectionError: String?
    var health: Health?
    var catalog = ModelsCatalog(defaultModel: "", models: [])

    // sidebar + selection
    var sidebar = Sidebar(bots: [], groups: [])
    var selection: Selection? { didSet { if selection != oldValue { Task { await openSelection() } } } }

    // bot view
    var bot: Bot?
    var dmId: String?
    var dmStatus = "idle"
    var messages: [Message] = []
    var activity: [Session] = []
    var routines: [Routine] = []
    var expanded: [String: [Message]] = [:]   // activity session id -> its messages
    // group view
    var group: GroupInfo?
    var members: [Member] = []
    var log: [LogEntry] = []
    // shared
    var pending: [Pending] = []
    var live: [String: LiveState] = [:]
    var queued: [String] = []
    var notices: [Notice] = []
    var usage = ""
    var memoryRequest: MemoryRequest?   // opens the Memory sheet ("team" or a bot id)
    var secretsOpen = false             // opens the Secrets sheet

    private(set) var client: APIClient?
    private var channelTask: Task<Void, Never>?
    private var sidebarTask: Task<Void, Never>?
    private var lastPendingCounts: [String: Int] = [:]

    init() {
        #if os(macOS)
        let fallback = "http://127.0.0.1:8765"
        #else
        let fallback = ""
        #endif
        serverURL = UserDefaults.standard.string(forKey: "serverURL") ?? fallback
        token = Keychain.get("token") ?? ""
    }

    var mainBot: Bot? { sidebar.bots.first(where: \.isMain) }
    var specialists: [Bot] { sidebar.bots.filter { !$0.isMain } }
    var needsYouCount: Int { sidebar.bots.reduce(0) { $0 + ($1.pending ?? 0) } + sidebar.groups.reduce(0) { $0 + $1.pending } }

    // MARK: - connection

    func connect() async {
        let trimmed = serverURL.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let url = URL(string: trimmed), url.scheme == "http" || url.scheme == "https", let host = url.host else {
            connectionError = "Enter the server address, e.g. https://192.168.4.40:8743"; connected = false; return
        }
        if url.scheme == "http" && !["127.0.0.1", "localhost", "::1"].contains(host) {
            connectionError = "Use the https:// address from your Mac's Pair iPhone window. Off the Mac, the connection must be encrypted."
            connected = false; return
        }
        connecting = true; connectionError = nil
        defer { connecting = false }
        let c = APIClient(base: url, token: token)
        do {
            health = try await c.call("GET", "/api/health", timeout: 10)  // fail fast, don't spin for a minute
            catalog = try await c.call("GET", "/api/models")
            client = c
            connected = true
            await refreshSidebar()
            startSidebarStream()
            Notifier.requestPermission()
            #if os(macOS)
            if selection == nil, let main = mainBot { selection = .bot(main.id); return }  // Mac opens on the main bot
            #endif
            await openSelection()  // iPhone opens on the bot list
        } catch {
            connected = false; client = nil
            connectionError = Self.explain(error, host: host)
        }
    }

    /// Turn "the request timed out" into what to actually check.
    static func explain(_ error: Error, host: String) -> String {
        if let api = error as? APIError { return api.errorDescription ?? "\(api)" }
        let code = (error as? URLError)?.code
        switch code {
        case .timedOut?, .cannotConnectToHost?, .networkConnectionLost?, .notConnectedToInternet?, .cannotFindHost?:
            #if os(iOS)
            return "Couldn't reach \(host). Check: the iPhone is on the same Wi-Fi as the Mac; Settings → Open Bot → Local Network is on; and \"Allow iPhone on this Wi-Fi\" is on in the Mac's menu bar."
            #else
            return "Couldn't reach \(host). Is the Open Bot server running?"
            #endif
        default:
            return error.localizedDescription
        }
    }

    func disconnect() {
        channelTask?.cancel(); sidebarTask?.cancel()
        client = nil; connected = false; selection = nil
    }

    private func stream(_ channel: String, handler: @escaping @MainActor (JSONValue) -> Void) -> Task<Void, Never> {
        Task { [weak self] in
            while !Task.isCancelled {
                guard let client = self?.client else { return }
                do { for try await ev in client.events(channel: channel) { handler(ev) } } catch {}
                if Task.isCancelled { return }
                try? await Task.sleep(for: .seconds(2))  // reconnect after a drop
            }
        }
    }

    private func startSidebarStream() {
        sidebarTask?.cancel()
        sidebarTask = stream("sidebar") { [weak self] _ in
            guard let self else { return }
            Task { await self.refreshSidebar() }
        }
    }

    func refreshSidebar() async {
        guard let client else { return }
        guard let s: Sidebar = try? await client.call("GET", "/api/sidebar") else { return }
        sidebar = s
        // Local notification when something new needs you (the Mac menu bar app is always running).
        var counts: [String: Int] = [:]
        for b in s.bots { counts[b.id] = b.pending ?? 0 }
        for g in s.groups { counts[g.id] = g.pending }
        for (id, n) in counts where n > (lastPendingCounts[id] ?? 0) && !lastPendingCounts.isEmpty {
            let name = s.bots.first { $0.id == id }?.name ?? s.groups.first { $0.id == id }?.name ?? "A bot"
            Notifier.post(title: "\(name) needs you", body: "Approve or answer in Open Bot.")
        }
        lastPendingCounts = counts
    }

    // MARK: - opening a bot or group

    func openSelection() async {
        channelTask?.cancel()
        live = [:]; queued = []; notices = []; expanded = [:]; usage = ""
        bot = nil; group = nil; pending = []
        guard let client, let selection else { return }
        do {
            switch selection {
            case .bot(let id):
                let d: DMResponse = try await client.call("GET", "/api/bots/\(id)/dm")
                bot = d.bot; dmId = d.session.id; dmStatus = d.session.status
                messages = d.messages; activity = d.activity; routines = d.routines; pending = d.pending
                channelTask = stream("bot:\(id)") { [weak self] in self?.onBotEvent($0) }
            case .group(let id):
                let d: GroupResponse = try await client.call("GET", "/api/groups/\(id)")
                group = d.group; members = d.members; log = d.log; pending = d.pending
                channelTask = stream("group:\(id)") { [weak self] in self?.onGroupEvent($0) }
            }
        } catch {
            notice(error.localizedDescription, error: true)
        }
    }

    func reloadBot() async {
        guard case .bot(let id) = selection, let client else { return }
        if let d: DMResponse = try? await client.call("GET", "/api/bots/\(id)/dm") {
            bot = d.bot; dmStatus = d.session.status; messages = d.messages
            activity = d.activity; routines = d.routines; pending = d.pending
        }
        await refreshSidebar()
    }

    func notice(_ text: String, error: Bool = false) { notices.append(Notice(text: text, error: error)) }

    // MARK: - live events

    private func patchLive(_ key: String, name: String, _ ev: JSONValue) {
        var l = live[key] ?? LiveState(name: name)
        switch ev["type"]?.string {
        case "text_delta": l.text += ev["text"]?.string ?? ""
        case "thinking_delta": l.thought += ev["text"]?.string ?? ""
        case "tool_start": l.tools.append(ev["name"]?.string ?? "tool")
        default: break
        }
        live[key] = l
    }

    private func onBotEvent(_ ev: JSONValue) {
        guard let dmId, let bot else { return }
        let type = ev["type"]?.string ?? ""
        if type == "pending", let p: Pending = ev["item"]?.decoded() { pending.append(p); return }
        if type == "pending_resolved" { pending.removeAll { $0.id == ev["id"]?.string }; return }
        guard ev["session_id"]?.string == dmId else { return onActivityEvent(ev) }
        switch type {
        case "text_delta", "thinking_delta", "tool_start": patchLive("dm", name: bot.name, ev)
        case "queued": if let t = ev["text"]?.string { queued.append(t) }
        case "message":
            guard let m: Message = ev["message"]?.decoded() else { return }
            messages.append(m)
            if m.role == "assistant" { live["dm"] = nil }
            if m.role == "user", let t = m.content.string, let i = queued.firstIndex(of: t) { queued.remove(at: i) }
        case "status":
            dmStatus = ev["status"]?.string ?? dmStatus
            if dmStatus == "running" { notices = [] } else { live["dm"] = nil }
        case "usage": usage = usageLine(ev, who: nil)
        case "routine_created": Task { await reloadBot() }
        case "notice": notice(ev["message"]?.string ?? "")
        case "error": live["dm"] = nil; notice(ev["message"]?.string ?? "Error", error: true)
        default: break
        }
    }

    private func onActivityEvent(_ ev: JSONValue) {
        guard let sid = ev["session_id"]?.string, ["message", "status"].contains(ev["type"]?.string ?? "") else { return }
        if !activity.contains(where: { $0.id == sid }) {
            Task {
                guard let client, let r: SessionDetail = try? await client.call("GET", "/api/sessions/\(sid)"),
                      r.session.botId == bot?.id, !activity.contains(where: { $0.id == sid }) else { return }
                activity.append(r.session)
            }
            return
        }
        guard let i = activity.firstIndex(where: { $0.id == sid }) else { return }
        if ev["type"]?.string == "status" { activity[i].status = ev["status"]?.string ?? activity[i].status }
        if ev["type"]?.string == "message", let m: Message = ev["message"]?.decoded() {
            if m.role == "assistant" {
                let t = (m.content.array ?? []).compactMap { $0["type"]?.string == "text" ? $0["text"]?.string : nil }.joined(separator: "\n")
                if !t.isEmpty { activity[i].summary = String(t.prefix(400)) }
            }
            expanded[sid]?.append(m)
        }
    }

    private func onGroupEvent(_ ev: JSONValue) {
        let botId = ev["bot_id"]?.string ?? ""
        switch ev["type"]?.string ?? "" {
        case "group_message":
            guard let e: LogEntry = ev["entry"]?.decoded() else { return }
            if let b = e.botId { live[b] = nil }
            log.append(e)
        case "text_delta", "thinking_delta", "tool_start": patchLive(botId, name: ev["bot"]?.string ?? "Bot", ev)
        case "status":
            if let i = members.firstIndex(where: { $0.id == botId }) { members[i].status = ev["status"]?.string ?? members[i].status }
            if ev["status"]?.string != "running" { live[botId] = nil }
        case "pending":
            if var p: Pending = ev["item"]?.decoded() { p.bot = ev["bot"]?.string; pending.append(p) }
        case "pending_resolved": pending.removeAll { $0.id == ev["id"]?.string }
        case "usage": usage = usageLine(ev, who: ev["bot"]?.string)
        case "error": live[botId] = nil; notice("\(ev["bot"]?.string ?? "Bot"): \(ev["message"]?.string ?? "Error")", error: true)
        default: break
        }
    }

    private func usageLine(_ ev: JSONValue, who: String?) -> String {
        let m = catalog.label(ev["model"]?.string)
        let head = who.map { "\($0) (\(m))" } ?? m
        return "\(head) · in \(ev["input_tokens"]?.int ?? 0) · cache read \(ev["cache_read_input_tokens"]?.int ?? 0) · out \(ev["output_tokens"]?.int ?? 0)"
    }

    // MARK: - actions

    func send(_ text: String) async {
        let text = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty, let client, let selection else { return }
        notices = []
        do {
            switch selection {
            case .bot(let id): try await client.send("POST", "/api/bots/\(id)/messages", body: ["text": text])
            case .group(let id): try await client.send("POST", "/api/groups/\(id)/messages", body: ["text": text])
            }
        } catch { notice(error.localizedDescription, error: true) }
    }

    func decide(_ p: Pending, approve: Bool) async {
        do { try await client?.send("POST", "/api/pending/\(p.id)", body: ["decision": approve ? "approve" : "deny"]) }
        catch { notice(error.localizedDescription, error: true) }
    }

    func answer(_ p: Pending, _ text: String) async {
        do { try await client?.send("POST", "/api/pending/\(p.id)/answer", body: ["text": text]) }
        catch { notice(error.localizedDescription, error: true) }
    }

    func patchBot(_ fields: [String: Any]) async throws {
        guard let id = bot?.id, let client else { return }
        try await client.send("PATCH", "/api/bots/\(id)", body: fields)
        await reloadBot()
    }

    func createBot(name: String, role: String, model: String) async throws {
        guard let client else { return }
        let b: Bot = try await client.call("POST", "/api/bots", body: ["name": name, "role": role, "model": model])
        await refreshSidebar(); selection = .bot(b.id)
    }

    func createGroup(name: String, botIds: [String]) async throws {
        guard let client else { return }
        let g: JSONValue = try await client.send("POST", "/api/groups", body: ["name": name, "bot_ids": botIds])
        await refreshSidebar()
        if let id = g["id"]?.string { selection = .group(id) }
    }

    func toggleThread(_ id: String) async {
        if expanded[id] != nil { expanded[id] = nil; return }
        if let r: SessionDetail = try? await client?.call("GET", "/api/sessions/\(id)") { expanded[id] = r.messages }
    }

    func routineAction(_ r: Routine, _ action: String) async {
        guard let client else { return }
        switch action {
        case "run": _ = try? await client.send("POST", "/api/routines/\(r.id)/run")
        case "toggle": _ = try? await client.send("PATCH", "/api/routines/\(r.id)", body: ["enabled": r.enabled == 0])
        case "delete": _ = try? await client.send("DELETE", "/api/routines/\(r.id)")
        default: break
        }
        await reloadBot()
    }

    func pairing() async -> Pairing? { try? await client?.call("GET", "/api/pairing") }

    // MARK: - memory ('team' or a bot id)

    private func memoryPath(_ scope: String, _ suffix: String = "") -> String { "/api/memory/\(scope)\(suffix)" }  // scope is "team" or a bot id

    func memoryFiles(_ scope: String) async throws -> [MemoryFile] {
        guard let client else { return [] }
        let r: MemoryList = try await client.call("GET", memoryPath(scope))
        return r.files
    }
    func memoryRead(_ scope: String, _ path: String) async throws -> String {
        guard let client else { return "" }
        let r: MemoryContent = try await client.call("GET", memoryPath(scope, "/file"), query: ["path": path])
        return r.content
    }
    func memoryWrite(_ scope: String, _ path: String, _ content: String) async throws {
        try await client?.send("PUT", memoryPath(scope, "/file"), body: ["path": path, "content": content])
    }
    func memoryDelete(_ scope: String, _ path: String) async throws {
        try await client?.send("DELETE", memoryPath(scope, "/file"), query: ["path": path])
    }

    // MARK: - secrets (values go in, never come back)

    func secrets() async throws -> SecretList {
        guard let client else { return SecretList(backend: "", secrets: []) }
        return try await client.call("GET", "/api/secrets")
    }
    /// fields: name, description, username, domains, bot_ids, and value only when it changes.
    func saveSecret(id: String?, fields: [String: Any]) async throws {
        if let id { try await client?.send("PATCH", "/api/secrets/\(id)", body: fields) }
        else { try await client?.send("POST", "/api/secrets", body: fields) }
    }
    func deleteSecret(_ id: String) async throws {
        try await client?.send("DELETE", "/api/secrets/\(id)")
    }

    /// openbot://main, openbot://bot/<id>, openbot://group/<id>, openbot://memory/<scope>, openbot://secrets
    func open(url: URL) {
        guard url.scheme == "openbot" else { return }
        let id = url.pathComponents.dropFirst().first
        switch url.host {
        case "main": if let m = mainBot { selection = .bot(m.id) }
        case "bot": if let id { selection = .bot(id) }
        case "group": if let id { selection = .group(id) }
        case "memory": memoryRequest = MemoryRequest(id: id ?? "team")
        case "secrets": secretsOpen = true
        default: break
        }
    }
}

struct MemoryRequest: Identifiable, Hashable { let id: String }

struct SessionDetail: Decodable {
    var session: Session
    var messages: [Message]
}

/// "Needs you" alerts. Mac only: the menu bar app is always running there. On iPhone a local
/// notification could only fire while you're already looking at the app (push needs APNs; roadmap).
enum Notifier {
    static func requestPermission() {
        #if os(macOS)
        UNUserNotificationCenter.current().requestAuthorization(options: [.alert, .sound, .badge]) { _, _ in }
        #endif
    }
    static func post(title: String, body: String) {
        #if os(iOS)
        return
        #endif
        let c = UNMutableNotificationContent()
        c.title = title; c.body = body; c.sound = .default
        UNUserNotificationCenter.current().add(UNNotificationRequest(identifier: UUID().uuidString, content: c, trigger: nil))
    }
}
