import Foundation

/// Display model for a conversation. Port of the web UI's `buildItems`: an agent turn
/// (assistant messages + the tool_result messages between them) folds into one Reply.

struct Step: Identifiable, Hashable {
    let id: String
    let tool: String
    let arg: String
    var res: String?
    var err = false
    var full = ""
}

struct Reply: Identifiable, Hashable {
    let id: String
    var at: String
    var endAt: String
    var thinking: [String] = []
    var steps: [Step] = []
    var texts: [String] = []
    var handoffs: [String] = []
    var notes: [String] = []
}

enum Item: Identifiable, Hashable {
    case user(id: String, text: String, at: String)
    case peer(id: String, from: String, text: String, at: String)
    case divider(id: String, text: String)
    case reply(Reply)

    var id: String {
        switch self {
        case .user(let id, _, _), .peer(let id, _, _, _), .divider(let id, _): return id
        case .reply(let r): return r.id
        }
    }
    var at: String {
        switch self {
        case .user(_, _, let at), .peer(_, _, _, let at): return at
        case .divider: return ""
        case .reply(let r): return r.at
        }
    }
}

enum Transcript {
    static func stepFor(_ b: JSONValue) -> Step {
        let i = b["input"] ?? .object([:])
        let s = { (k: String) in i[k]?.string ?? "" }
        let name = b["name"]?.string ?? "tool"
        let (tool, arg): (String, String) = {
            switch name {
            case "bash": return ("bash", s("command").isEmpty ? "restart" : s("command"))
            case "str_replace_based_edit_tool": return ("files", "\(s("command")) \(s("path"))")
            case "memory": return ("memory", "\(s("command")) \(s("path"))")
            case "web_search": return ("web", s("query"))
            case "web_fetch": return ("fetch", s("url"))
            case "message_bot": return ("ask", "\(s("bot")): \(s("message"))")
            case "notify_bot": return ("notify", "\(s("bot")): \(s("message"))")
            case "list_bots": return ("team", "list teammates")
            case "list_secrets": return ("secrets", "list secrets")
            case "run_with_secrets":
                let names = (i["secrets"]?.array ?? []).compactMap(\.string).map { "$" + $0 }.joined(separator: " ")
                return ("bash+secrets", "\(names) \(s("command"))")
            case "schedule_routine": return ("routine", "\(s("name")) · \(s("cron"))")
            case "ask_user": return ("ask you", s("question"))
            default: return (name, i.compact)
            }
        }()
        return Step(id: b["id"]?.string ?? UUID().uuidString, tool: tool, arg: arg)
    }

    static func summarize(_ raw: String, err: Bool) -> String {
        if err { return raw.range(of: "declined", options: .caseInsensitive) != nil ? "declined" : "error" }
        if let r = raw.range(of: #"\[exit code (\d+)\]"#, options: .regularExpression) {
            return "exit " + raw[r].filter(\.isNumber)
        }
        let first = raw.split(separator: "\n").first { !$0.trimmingCharacters(in: .whitespaces).isEmpty }.map(String.init) ?? "ok"
        return first.count > 36 ? String(first.prefix(36)) + "…" : first
    }

    static func build(_ messages: [Message]) -> [Item] {
        var items: [Item] = []
        var reply: Reply?
        var replyIndex: Int?
        var stepIndex: [String: (Int, Int)] = [:]  // tool_use id -> (item index, step index)

        func commit() { if let r = reply, let i = replyIndex { items[i] = .reply(r) } }
        func endReply() { commit(); reply = nil; replyIndex = nil }
        func setStep(_ id: String, _ f: (inout Step) -> Void) {
            guard let (ii, si) = stepIndex[id] else { return }
            if ii == replyIndex, var r = reply { f(&r.steps[si]); reply = r }
            else if case .reply(var r) = items[ii] { f(&r.steps[si]); items[ii] = .reply(r) }
        }

        for m in messages {
            if m.role == "user" {
                if let c = m.content.string {
                    let key = "m\(m.id)"
                    if c.hasPrefix("[Message from your teammate bot '"), let close = c.range(of: "']: ") {
                        let from = String(c[c.index(c.startIndex, offsetBy: 33)..<close.lowerBound])
                        var text = String(c[close.upperBound...])
                        if let w = text.range(of: "\n\n'\(from)' is waiting for your answer") { text = String(text[..<w.lowerBound]) }
                        if let w = text.range(of: "\n\n(Report back: ") { text = String(text[..<w.lowerBound]) }
                        endReply(); items.append(.peer(id: key, from: from, text: text, at: m.createdAt))
                    } else if c.hasPrefix("[Scheduled routine '"), let end = c.range(of: "' fired") {
                        let name = c[c.index(c.startIndex, offsetBy: 20)..<end.lowerBound]
                        endReply(); items.append(.divider(id: key, text: "Routine “\(name)” started"))
                    } else if c.hasPrefix("[Note: "), c.hasSuffix("]") {
                        commit(); items.append(.divider(id: key, text: String(c.dropFirst(7).dropLast())))
                        if replyIndex != nil { replyIndex = nil; reply = nil }  // a note ends the visual block
                    } else if c.hasPrefix("[Group chat ") {
                        continue
                    } else {
                        endReply(); items.append(.user(id: key, text: c, at: m.createdAt))
                    }
                    continue
                }
                for b in m.content.array ?? [] where b["type"]?.string == "tool_result" {
                    guard let id = b["tool_use_id"]?.string else { continue }
                    let raw: String = b["content"]?.string ?? (b["content"]?.array ?? []).compactMap { $0["text"]?.string }.joined(separator: " ")
                    let err = b["is_error"]?.bool ?? false
                    setStep(id) { $0.err = err; $0.res = summarize(raw, err: err); $0.full = String(raw.prefix(2000)) }
                }
                continue
            }
            // assistant
            if reply == nil {
                reply = Reply(id: "r\(m.id)", at: m.createdAt, endAt: m.createdAt)
                items.append(.reply(reply!)); replyIndex = items.count - 1
            }
            reply!.endAt = m.createdAt
            for b in m.content.array ?? [] {
                switch b["type"]?.string ?? "" {
                case "thinking": if let t = b["thinking"]?.string, !t.isEmpty { reply!.thinking.append(t) }
                case "text": if let t = b["text"]?.string, !t.isEmpty { reply!.texts.append(t) }
                case "tool_use", "server_tool_use":
                    let s = stepFor(b)
                    reply!.steps.append(s)
                    stepIndex[s.id] = (replyIndex!, reply!.steps.count - 1)
                    let bot = b["input"]?["bot"]?.string ?? ""
                    if b["name"]?.string == "message_bot" { reply!.handoffs.append("Asked \(bot)") }
                    if b["name"]?.string == "notify_bot" { reply!.handoffs.append("Handed off to \(bot)") }
                case "web_search_tool_result":
                    if let id = b["tool_use_id"]?.string {
                        let r = b["content"]?.array.map { "\($0.count) results" } ?? "error"
                        setStep(id) { $0.res = r }
                    }
                case "web_fetch_tool_result":
                    if let id = b["tool_use_id"]?.string {
                        let ok = b["content"]?["type"]?.string == "web_fetch_result"
                        setStep(id) { $0.res = ok ? "fetched" : "error" }
                    }
                case "compaction": reply!.notes.append("Earlier context was compacted")
                case "fallback": reply!.notes.append("Answered by a fallback model")
                default: break
                }
            }
        }
        commit()
        return items
    }
}

enum Clock {
    private static let iso: ISO8601DateFormatter = {
        let f = ISO8601DateFormatter(); f.formatOptions = [.withInternetDateTime]; return f
    }()
    static func date(_ s: String) -> Date? { iso.date(from: s) }
    static func short(_ s: String?) -> String {
        guard let s, let d = date(s) else { return "" }
        if Calendar.current.isDateInToday(d) { return d.formatted(date: .omitted, time: .shortened) }
        return d.formatted(.dateTime.month(.abbreviated).day())
    }
}
