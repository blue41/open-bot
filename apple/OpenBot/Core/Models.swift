import Foundation

// Mirrors of the Open Bot server's JSON. Explicit CodingKeys (no snake_case strategy) so keys
// inside JSONValue payloads (message content, tool inputs) are never rewritten.

struct Bot: Decodable, Identifiable, Hashable {
    let id: String
    var name: String
    var role: String
    var autonomy: String
    var isMainRaw: Int
    var model: String?
    var effectiveModel: String?
    var pending: Int?
    var busy: Bool?
    var routines: Int?
    var last: String?
    var isMain: Bool { isMainRaw != 0 }

    enum CodingKeys: String, CodingKey {
        case id, name, role, autonomy, model, pending, busy, routines, last
        case isMainRaw = "is_main", effectiveModel = "effective_model"
    }
}

struct GroupSummary: Decodable, Identifiable, Hashable {
    let id: String
    var name: String
    var members: [String]
    var last: String?
    var pending: Int
    var busy: Bool
}

struct Sidebar: Decodable {
    var bots: [Bot]
    var groups: [GroupSummary]
}

struct Session: Decodable, Identifiable, Hashable {
    let id: String
    var botId: String
    var title: String
    var status: String
    var origin: String
    var createdAt: String
    var summary: String?
    enum CodingKeys: String, CodingKey {
        case id, title, status, origin, summary
        case botId = "bot_id", createdAt = "created_at"
    }
}

struct Message: Decodable, Identifiable, Hashable {
    let id: Int
    var role: String
    var content: JSONValue
    var createdAt: String
    enum CodingKeys: String, CodingKey { case id, role, content, createdAt = "created_at" }
}

struct Pending: Decodable, Identifiable, Hashable {
    let id: String
    var sessionId: String
    var toolUseId: String
    var kind: String
    var toolName: String
    var toolInput: JSONValue
    var reason: String
    var createdAt: String
    var bot: String?
    enum CodingKeys: String, CodingKey {
        case id, kind, reason, bot
        case sessionId = "session_id", toolUseId = "tool_use_id", toolName = "tool_name"
        case toolInput = "tool_input", createdAt = "created_at"
    }
}

struct Routine: Decodable, Identifiable, Hashable {
    let id: String
    var name: String
    var cron: String
    var prompt: String
    var enabled: Int
}

struct DMResponse: Decodable {
    var bot: Bot
    var session: Session
    var messages: [Message]
    var pending: [Pending]
    var activity: [Session]
    var routines: [Routine]
}

struct GroupInfo: Decodable, Hashable {
    let id: String
    var name: String
}

struct Member: Decodable, Identifiable, Hashable {
    let id: String
    var name: String
    var role: String
    var status: String
    var model: String?
    var lead: Bool
}

struct LogEntry: Decodable, Identifiable, Hashable {
    let id: Int
    var speaker: String
    var botId: String?
    var text: String
    var createdAt: String
    enum CodingKeys: String, CodingKey { case id, speaker, text, botId = "bot_id", createdAt = "created_at" }
}

struct GroupResponse: Decodable {
    var group: GroupInfo
    var members: [Member]
    var log: [LogEntry]
    var pending: [Pending]
}

struct ModelInfo: Decodable, Identifiable, Hashable {
    let id: String
    var label: String
    var note: String
}

struct ModelsCatalog: Decodable {
    var defaultModel: String
    var models: [ModelInfo]
    enum CodingKeys: String, CodingKey { case models, defaultModel = "default" }
    func label(_ id: String?) -> String {
        guard let id else { return "" }
        return models.first { $0.id == id }?.label ?? id
    }
}

struct Health: Decodable {
    var ok: Bool
    var model: String
    var hasCredentials: Bool
    var authMode: String
    enum CodingKeys: String, CodingKey { case ok, model, hasCredentials = "has_credentials", authMode = "auth_mode" }
}

struct Pairing: Decodable {
    var token: String
    var port: Int
    var lanEnabled: Bool
    var urls: [String]
    var certSha256: String?
    enum CodingKeys: String, CodingKey { case token, port, urls, lanEnabled = "lan_enabled", certSha256 = "cert_sha256" }
}

/// A website login (domains set; the value is its password) or a key for commands. The value
/// itself is never sent to the app; it can only be set.
struct Secret: Decodable, Identifiable, Hashable {
    var id: String
    var name: String
    var description: String
    var username: String
    var domains: [String]
    var valueSet: Bool
    var botIds: [String]
    enum CodingKeys: String, CodingKey {
        case id, name, description, username, domains, valueSet = "value_set", botIds = "bot_ids"
    }
}

struct SecretList: Decodable { var backend: String; var secrets: [Secret] }

struct MemoryFile: Decodable, Identifiable, Hashable {
    var path: String
    var size: Int
    var updatedAt: String
    var id: String { path }
    enum CodingKeys: String, CodingKey { case path, size, updatedAt = "updated_at" }
}

struct MemoryList: Decodable { var scope: String; var files: [MemoryFile] }
struct MemoryContent: Decodable { var path: String; var content: String }

enum Selection: Hashable {
    case bot(String)
    case group(String)
}
