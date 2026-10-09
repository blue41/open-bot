import SwiftUI

/// Scrollable transcript column (max 680pt wide, like the web UI) that follows new content.
struct TranscriptScroll<Content: View>: View {
    let changeKey: Int
    @ViewBuilder var content: Content
    var body: some View {
        ScrollViewReader { proxy in
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 24) {
                    content
                    Color.clear.frame(height: 1).id("bottom")
                }
                .frame(maxWidth: 680 * Theme.scale)
                .padding(.horizontal, 20).padding(.vertical, 24)
                .frame(maxWidth: .infinity)
            }
            .scrollDismissesKeyboard(.interactively)
            .onAppear { proxy.scrollTo("bottom", anchor: .bottom) }
            .onChange(of: changeKey) { withAnimation(.easeOut(duration: 0.2)) { proxy.scrollTo("bottom", anchor: .bottom) } }
        }
    }
}

struct BotChatView: View {
    @Environment(AppModel.self) private var model
    @State private var editing = false

    var body: some View {
        if let bot = model.bot {
            let items = Transcript.build(model.messages)
            let waiting = Set(model.pending.map(\.toolUseId))
            let running = model.dmStatus == "running"
            let earlier = model.activity.filter { $0.origin == "chat" }
            let work = model.activity.filter { $0.origin != "chat" }
            VStack(spacing: 0) {
                header(bot)
                if !model.routines.isEmpty { routinesBar }
                TranscriptScroll(changeKey: items.count &+ model.live.count &+ model.pending.count &+ model.queued.count &+ model.notices.count &+ (model.live["dm"]?.text.count ?? 0)) {
                    if items.isEmpty && work.isEmpty && earlier.isEmpty && model.queued.isEmpty && model.live.isEmpty {
                        EmptyBot(bot: bot)
                    }
                    if !earlier.isEmpty { EarlierRow(sessions: earlier, botName: bot.name) }
                    ForEach(merged(items: items, work: work), id: \.id) { row in
                        switch row {
                        case .item(let it, let last): ItemView(item: it, botName: bot.name, running: running && last, waitingOn: waiting)
                        case .activity(let s): ActivityRow(session: s, botName: bot.name)
                        }
                    }
                    ForEach(model.pending) { ApprovalCard(p: $0, who: $0.bot ?? bot.name) }
                    ForEach(Array(model.queued.enumerated()), id: \.offset) { UserBubble(text: $0.element, at: nil, queued: true) }
                    ForEach(model.notices) { NoticeRow(notice: $0) }
                    ForEach(model.live.sorted(by: { $0.key < $1.key }), id: \.key) { LiveReplyView(live: $0.value) }
                }
                if !model.usage.isEmpty {
                    Text(model.usage).font(Theme.mono(10.5)).foregroundStyle(Theme.dim2).frame(maxWidth: 680 * Theme.scale, alignment: .leading).padding(.horizontal, 20)
                }
                Composer(placeholder: "Message \(bot.name)…") { _ in
                    ModelPicker(bot: bot)
                    Button(bot.autonomy == "autonomous" ? "Auto" : "Ask first") {
                        Task { try? await model.patchBot(["autonomy": bot.autonomy == "autonomous" ? "supervised" : "autonomous"]) }
                    }.buttonStyle(ChipStyle())
                }
            }
            .background(Theme.bg)
            #if os(iOS)
            .navigationTitle(bot.name).navigationBarTitleDisplayMode(.inline)
            #endif
            .sheet(isPresented: $editing) { EditBotSheet(bot: bot) }
        } else {
            ProgressView().frame(maxWidth: .infinity, maxHeight: .infinity).background(Theme.bg)
        }
    }

    private enum Row: Identifiable {
        case item(Item, last: Bool), activity(Session)
        var id: String { switch self { case .item(let i, _): return i.id; case .activity(let s): return s.id } }
        var at: String { switch self { case .item(let i, _): return i.at; case .activity(let s): return s.createdAt } }
    }
    private func merged(items: [Item], work: [Session]) -> [Row] {
        var rows: [Row] = items.enumerated().map { .item($1, last: $0 == items.count - 1) }
        rows += work.map { .activity($0) }
        // Stable merge by timestamp; items without a time (dividers) keep their place.
        return rows.enumerated().sorted { a, b in
            let (x, y) = (a.element.at, b.element.at)
            if x.isEmpty || y.isEmpty || x == y { return a.offset < b.offset }
            return x < y
        }.map(\.element)
    }

    @ViewBuilder private func header(_ bot: Bot) -> some View {
        HStack(spacing: 14) {
            Tile(name: bot.name, size: 38, radius: 9, font: 13)
            VStack(alignment: .leading, spacing: 3) {
                HStack(spacing: 8) {
                    Text(bot.name).font(Theme.ui(17, .semibold)).foregroundStyle(Theme.text).lineLimit(1).layoutPriority(1)
                    if bot.isMain { TagLabel(text: "MAIN") }
                    Button { editing = true } label: { Image(systemName: "pencil") }.buttonStyle(.plain).foregroundStyle(Theme.dim)
                        .help("Rename or change role")
                    Button { model.memoryRequest = MemoryRequest(id: bot.id) } label: { Image(systemName: "brain") }
                        .buttonStyle(.plain).foregroundStyle(Theme.dim).help("Memory: what \(bot.name) and the team remember")
                    StatusDot(color: Theme.statusColor(model.dmStatus), pulsing: model.dmStatus == "running")
                    #if os(macOS)
                    Text(Theme.statusText(model.dmStatus)).font(Theme.mono(10.5)).foregroundStyle(Theme.dim).lineLimit(1)
                    #endif
                }
                Text(bot.role).font(Theme.ui(12.5)).foregroundStyle(Theme.muted2).lineLimit(1)
            }
            Spacer(minLength: 8)
            #if os(macOS)
            if !bot.isMain {
                Button("Make main") { Task { try? await model.patchBot(["is_main": true]) } }.buttonStyle(.bordered).controlSize(.small)
            }
            AutonomyControl(bot: bot)
            #endif
        }
        .padding(.horizontal, 24).padding(.vertical, 14)
        .overlay(alignment: .bottom) { Rectangle().fill(Theme.line).frame(height: 1) }
    }

    private var routinesBar: some View {
        ScrollView(.horizontal, showsIndicators: false) {
            HStack(spacing: 8) {
                SectionLabel(text: "Routines")
                ForEach(model.routines) { r in
                    HStack(spacing: 6) {
                        Text("⏰ \(r.name)").font(Theme.ui(12))
                        Text(r.cron).font(Theme.mono(11)).foregroundStyle(Theme.dim)
                        Button("Run") { Task { await model.routineAction(r, "run") } }
                        Button(r.enabled != 0 ? "Pause" : "Resume") { Task { await model.routineAction(r, "toggle") } }
                        Button("✕", role: .destructive) { Task { await model.routineAction(r, "delete") } }
                    }
                    .buttonStyle(.bordered).controlSize(.mini)
                    .padding(.leading, 9).padding(.trailing, 4).padding(.vertical, 3)
                    .overlay(RoundedRectangle(cornerRadius: 8).stroke(Theme.line2))
                }
            }.padding(.horizontal, 24).padding(.vertical, 8)
        }
        .overlay(alignment: .bottom) { Rectangle().fill(Theme.line).frame(height: 1) }
    }
}

struct AutonomyControl: View {
    @Environment(AppModel.self) private var model
    let bot: Bot
    var body: some View {
        HStack(spacing: 10) {
            SectionLabel(text: "Autonomy")
            Picker("Autonomy", selection: Binding(get: { bot.autonomy }, set: { v in Task { try? await model.patchBot(["autonomy": v]) } })) {
                Text("Ask first").tag("supervised")
                Text("Auto").tag("autonomous")
            }
            .pickerStyle(.segmented).labelsHidden().frame(width: 150)
        }
    }
}

struct ModelPicker: View {
    @Environment(AppModel.self) private var model
    let bot: Bot
    var body: some View {
        Menu {
            Button("Default (\(model.catalog.label(model.catalog.defaultModel)))") { set("") }
            ForEach(model.catalog.models) { m in
                Button { set(m.id) } label: { Text(m.label); Text(m.note) }
            }
        } label: {
            Text(bot.model.map { model.catalog.label($0) } ?? "Default (\(model.catalog.label(model.catalog.defaultModel)))")
        }
        .menuStyle(.borderlessButton).fixedSize()
        .font(Theme.ui(12)).foregroundStyle(Theme.muted2)
        .padding(.horizontal, 8).padding(.vertical, 3).background(Theme.s5, in: RoundedRectangle(cornerRadius: 5))
    }
    private func set(_ id: String) { Task { try? await model.patchBot(["model": id]) } }
}

struct ChipStyle: ButtonStyle {
    func makeBody(configuration: Configuration) -> some View {
        configuration.label.font(Theme.ui(12)).foregroundStyle(configuration.isPressed ? Theme.text2 : Theme.muted2)
            .padding(.horizontal, 8).padding(.vertical, 3).background(Theme.s5, in: RoundedRectangle(cornerRadius: 5))
    }
}

struct Composer<Chips: View>: View {
    @Environment(AppModel.self) private var model
    let placeholder: String
    @ViewBuilder var chips: (_ insert: @escaping (String) -> Void) -> Chips
    @State private var draft = ""
    @State private var popIdx = 0
    @State private var popDismissed = false
    @FocusState private var focused: Bool

    var body: some View {
        let matches = mentionMatches
        VStack(alignment: .leading, spacing: 10) {
            if !matches.isEmpty { mentionPop(matches) }
            TextField(placeholder, text: $draft, axis: .vertical)
                .textFieldStyle(.plain).font(Theme.ui(14.5)).lineLimit(1...8)
                .focused($focused)
                .onSubmit { if let c = matches[safe: popIdx] { choose(c) } else { send() } }
                .onChange(of: draft) { popIdx = 0; popDismissed = false }
                .onKeyPress(.downArrow) { move(1, matches) }
                .onKeyPress(.upArrow) { move(-1, matches) }
                .onKeyPress(.tab) { guard let c = matches[safe: popIdx] else { return .ignored }; choose(c); return .handled }
                .onKeyPress(.return) { guard let c = matches[safe: popIdx] else { return .ignored }; choose(c); return .handled }
                .onKeyPress(.escape) { guard !matches.isEmpty else { return .ignored }; popDismissed = true; return .handled }
            HStack(spacing: 8) {
                chips { add in
                    draft = draft.isEmpty || draft.hasSuffix(" ") ? draft + add : draft + " " + add
                    focused = true
                }
                Spacer()
                #if os(macOS)
                Text("⌥↵ new line").font(Theme.mono(10.5)).foregroundStyle(Theme.muted2)
                #endif
                Button("Send", action: send)
                    .buttonStyle(.plain).font(Theme.ui(12.5, .semibold))
                    .padding(.horizontal, 12).padding(.vertical, 6)
                    .background(Theme.text, in: RoundedRectangle(cornerRadius: 7)).foregroundStyle(Color(hex: 0x141312))
                    .keyboardShortcut(.return, modifiers: .command)
            }
        }
        .padding(EdgeInsets(top: 12, leading: 14, bottom: 10, trailing: 12))
        .background(Theme.s2, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
        .overlay(RoundedRectangle(cornerRadius: 12, style: .continuous).stroke(focused ? Color.white.opacity(0.18) : Theme.line3))
        .frame(maxWidth: 680 * Theme.scale)
        .padding(.horizontal, 20).padding(.bottom, 16).padding(.top, 6)
        .frame(maxWidth: .infinity)
    }

    private func send() {
        let t = draft
        guard !t.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return }
        draft = ""
        Task { await model.send(t) }
    }

    // ---------- @ autocomplete (mirrors the web UI's mention popup) ----------
    private struct Candidate: Hashable { let name: String; let role: String; let bot: Bool }

    /// Group: its members plus @everyone. DM: every other bot (a teammate to hand off to).
    private var candidates: [Candidate] {
        switch model.selection {
        case .group:
            return model.members.map { Candidate(name: $0.name, role: $0.role, bot: true) }
                + [Candidate(name: "everyone", role: "Every bot in this group", bot: false)]
        case .bot(let id):
            return model.sidebar.bots.filter { $0.id != id }.map { Candidate(name: $0.name, role: $0.role, bot: true) }
        case nil:
            return []
        }
    }

    /// The half-typed `@word` at the end of the draft (TextField has no caret API, so only the end counts).
    private var mentionQuery: String? {
        guard let at = draft.lastIndex(of: "@") else { return nil }
        if at != draft.startIndex && !draft[draft.index(before: at)].isWhitespace { return nil }
        let q = draft[draft.index(after: at)...]
        guard q.allSatisfy({ $0.isLetter || $0.isNumber || $0 == "_" || $0 == "-" }) else { return nil }
        return q.lowercased()
    }

    private var mentionMatches: [Candidate] {
        guard !popDismissed, let q = mentionQuery else { return [] }
        let all = candidates
        let starts = all.filter { $0.name.lowercased().hasPrefix(q) }
        let contains = all.filter { !$0.name.lowercased().hasPrefix(q) && $0.name.lowercased().contains(q) }
        return starts + contains
    }

    private func move(_ d: Int, _ matches: [Candidate]) -> KeyPress.Result {
        guard !matches.isEmpty else { return .ignored }
        popIdx = (popIdx + d + matches.count) % matches.count
        return .handled
    }

    private func choose(_ c: Candidate) {
        guard let at = draft.lastIndex(of: "@") else { return }
        draft = String(draft[..<at]) + "@\(c.name) "
        focused = true
    }

    private func mentionPop(_ matches: [Candidate]) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            Text({ if case .group = model.selection { return "MENTION IN THIS GROUP" } else { return "MENTION A TEAMMATE" } }())
                .font(Theme.mono(10)).foregroundStyle(Theme.dim2).padding(.horizontal, 8).padding(.top, 2)
            ForEach(Array(matches.prefix(6).enumerated()), id: \.element) { k, c in
                Button { choose(c) } label: {
                    HStack(spacing: 9) {
                        if c.bot {
                            Tile(name: c.name, size: 22, radius: 6, font: 9)
                        } else {
                            Text("@").font(Theme.ui(11, .semibold)).foregroundStyle(Theme.amber)
                                .frame(width: 22, height: 22).background(Theme.s5, in: RoundedRectangle(cornerRadius: 6))
                        }
                        VStack(alignment: .leading, spacing: 1) {
                            Text("@\(c.name)").font(Theme.ui(13, .semibold)).foregroundStyle(Theme.text)
                            Text(c.role).font(Theme.ui(11.5)).foregroundStyle(Theme.muted2).lineLimit(1)
                        }
                        Spacer(minLength: 0)
                    }
                    .padding(.horizontal, 8).padding(.vertical, 5)
                    .background(k == popIdx ? Theme.s4 : Color.clear, in: RoundedRectangle(cornerRadius: 7))
                    .contentShape(Rectangle())
                }.buttonStyle(.plain)
            }
        }
        .padding(4)
        .background(Theme.s1, in: RoundedRectangle(cornerRadius: 10))
        .overlay(RoundedRectangle(cornerRadius: 10).stroke(Theme.line3))
    }
}

private extension Array {
    subscript(safe i: Int) -> Element? { indices.contains(i) ? self[i] : nil }
}

struct EmptyBot: View {
    let bot: Bot
    var body: some View {
        VStack(spacing: 6) {
            Tile(name: bot.name, size: 52, radius: 12, font: 18)
            Text(bot.name).font(Theme.ui(15, .semibold)).foregroundStyle(Theme.text).padding(.top, 4)
            Text(bot.role).multilineTextAlignment(.center)
            Text("This is your direct line to \(bot.name). Give it a job, and it'll come back when it's done or when it needs you.")
                .multilineTextAlignment(.center).padding(.top, 8)
        }
        .font(Theme.ui(13.5)).foregroundStyle(Theme.muted2)
        .frame(maxWidth: 420).frame(maxWidth: .infinity).padding(.top, 60)
    }
}

struct EarlierRow: View {
    @Environment(AppModel.self) private var model
    let sessions: [Session]
    let botName: String
    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            SectionLabel(text: "Earlier")
            FlowChips(sessions: sessions)
            ForEach(sessions.filter { model.expanded[$0.id] != nil }) { s in
                NestedThread(messages: model.expanded[s.id] ?? [], botName: botName, running: false)
            }
        }
    }
}

struct FlowChips: View {
    @Environment(AppModel.self) private var model
    let sessions: [Session]
    var body: some View {
        ScrollView(.horizontal, showsIndicators: false) {
            HStack(spacing: 6) {
                ForEach(sessions) { s in
                    Button { Task { await model.toggleThread(s.id) } } label: {
                        HStack(spacing: 8) {
                            Text(s.title).font(Theme.ui(12.5)).lineLimit(1)
                            Text(Clock.short(s.createdAt)).font(Theme.mono(10.5)).foregroundStyle(Theme.dim2)
                        }
                        .padding(.horizontal, 10).padding(.vertical, 6)
                        .background(model.expanded[s.id] != nil ? Theme.s3 : Color.clear, in: RoundedRectangle(cornerRadius: 7))
                        .overlay(RoundedRectangle(cornerRadius: 7).stroke(Color.white.opacity(0.07)))
                        .foregroundStyle(Theme.muted)
                    }.buttonStyle(.plain)
                }
            }
        }
    }
}

struct ActivityRow: View {
    @Environment(AppModel.self) private var model
    let session: Session
    let botName: String
    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Button { Task { await model.toggleThread(session.id) } } label: {
                DividerRow {
                    HStack(spacing: 7) {
                        Text(session.origin == "routine" ? "⏰" : "↔")
                        Text(session.title).lineLimit(1)
                        StatusDot(color: Theme.statusColor(session.status), pulsing: session.status == "running")
                        Text(Theme.statusText(session.status))
                        Text(model.expanded[session.id] != nil ? "▴" : "▾")
                    }
                }
            }.buttonStyle(.plain).help(session.summary ?? "")
            if let msgs = model.expanded[session.id] {
                NestedThread(messages: msgs, botName: botName, running: session.status == "running")
            }
        }
    }
}

struct NestedThread: View {
    let messages: [Message]
    let botName: String
    let running: Bool
    var body: some View {
        let items = Transcript.build(messages)
        VStack(alignment: .leading, spacing: 18) {
            if items.isEmpty { Text("Nothing yet").font(Theme.ui(12)).foregroundStyle(Theme.dim) }
            ForEach(Array(items.enumerated()), id: \.element.id) { i, it in
                ItemView(item: it, botName: botName, running: running && i == items.count - 1)
            }
        }
        .padding(.leading, 16).padding(.vertical, 4)
        .overlay(alignment: .leading) { Rectangle().fill(Theme.line3).frame(width: 1) }
    }
}

struct GroupChatView: View {
    @Environment(AppModel.self) private var model
    var body: some View {
        if let group = model.group {
            let lead = model.members.first(where: \.lead)
            VStack(spacing: 0) {
                HStack(spacing: 12) {
                    HStack(spacing: -6) {
                        ForEach(model.members) { m in
                            Tile(name: m.name, size: 30, radius: 8, font: 10)
                                .overlay(RoundedRectangle(cornerRadius: 8).stroke(Theme.bg, lineWidth: 2))
                        }
                    }
                    VStack(alignment: .leading, spacing: 3) {
                        Text(group.name).font(Theme.ui(17, .semibold)).foregroundStyle(Theme.text)
                        Text(model.members.map(\.name).joined(separator: ", ") + (lead.map { " · \($0.name) routes your messages" } ?? ""))
                            .font(Theme.ui(12.5)).foregroundStyle(Theme.muted2).lineLimit(1)
                    }.padding(.leading, 6)
                    Spacer()
                    #if os(macOS)
                    ForEach(model.members) { m in
                        HStack(spacing: 5) {
                            StatusDot(color: Theme.statusColor(m.status), pulsing: m.status == "running")
                            Text(m.name).font(Theme.mono(10.5)).foregroundStyle(Theme.dim)
                        }.help(m.role + " · " + model.catalog.label(m.model))
                    }
                    #endif
                }
                .padding(.horizontal, 24).padding(.vertical, 14)
                .overlay(alignment: .bottom) { Rectangle().fill(Theme.line).frame(height: 1) }

                TranscriptScroll(changeKey: model.log.count &+ model.live.count &+ model.pending.count &+ model.notices.count &+ model.live.values.reduce(0) { $0 + $1.text.count }) {
                    if model.log.isEmpty && model.live.isEmpty {
                        Text("Everyone here sees every message. \(lead.map { "\($0.name) answers by default; " } ?? "")@mention a bot to bring it in, and bots can @mention each other.")
                            .font(Theme.ui(13.5)).foregroundStyle(Theme.muted2).multilineTextAlignment(.center)
                            .frame(maxWidth: 420).frame(maxWidth: .infinity).padding(.top, 60)
                    }
                    ForEach(model.log) { e in
                        switch e.speaker {
                        case "You": UserBubble(text: e.text, at: e.createdAt)
                        case "system": DividerRow { Text(e.text) }
                        default: ReplyView(reply: Reply(id: "g\(e.id)", at: e.createdAt, endAt: e.createdAt, texts: [e.text]), name: e.speaker)
                        }
                    }
                    ForEach(model.pending) { ApprovalCard(p: $0, who: $0.bot ?? "A bot") }
                    ForEach(model.notices) { NoticeRow(notice: $0) }
                    ForEach(model.live.sorted(by: { $0.key < $1.key }), id: \.key) { LiveReplyView(live: $0.value) }
                }
                Composer(placeholder: "Message \(group.name), or @ a bot…") { insert in
                    ForEach(model.members) { m in
                        Button("@\(m.name)") { insert("@\(m.name) ") }.buttonStyle(ChipStyle())
                    }
                }
            }
            .background(Theme.bg)
            #if os(iOS)
            .navigationTitle(group.name).navigationBarTitleDisplayMode(.inline)
            #endif
        } else {
            ProgressView().frame(maxWidth: .infinity, maxHeight: .infinity).background(Theme.bg)
        }
    }
}
