import SwiftUI

struct UserBubble: View {
    @Environment(AppModel.self) private var model
    let text: String
    let at: String?
    var queued = false
    var body: some View {
        VStack(alignment: .trailing, spacing: 6) {
            Text("YOU · \(queued ? "QUEUED" : Clock.short(at))").font(Theme.mono(10.5)).foregroundStyle(Theme.dim2)
            Text(highlightMentions(AttributedString(text), bots: model.sidebar.bots)).font(Theme.ui(15)).foregroundStyle(Theme.text).textSelection(.enabled)
                .padding(.horizontal, 14).padding(.vertical, 10)
                .background(Theme.s5, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
                .overlay(RoundedRectangle(cornerRadius: 10, style: .continuous).stroke(Color.white.opacity(0.05)))
        }
        .frame(maxWidth: .infinity, alignment: .trailing)
        .padding(.leading, 48)
        .opacity(queued ? 0.55 : 1)
    }
}

struct ReplyHeader: View {
    let name: String
    let trailing: String
    var body: some View {
        HStack(spacing: 8) {
            Tile(name: name, size: 20, radius: 5, font: 8.5)
            Text(name).font(Theme.ui(13, .semibold)).foregroundStyle(Theme.text)
            Text(trailing).font(Theme.mono(10.5)).foregroundStyle(Theme.dim2)
        }
    }
}

struct PeerView: View {
    @Environment(AppModel.self) private var model
    let from: String
    let to: String
    let text: String
    let at: String
    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            ReplyHeader(name: from, trailing: "to \(to) · \(Clock.short(at))")
            Text(highlightMentions(markdown(text), bots: model.sidebar.bots)).font(Theme.ui(14.5)).foregroundStyle(Theme.text2).textSelection(.enabled)
                .padding(.horizontal, 14).padding(.vertical, 10).frame(maxWidth: .infinity, alignment: .leading)
                .background(Theme.s2, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
                .overlay(RoundedRectangle(cornerRadius: 10, style: .continuous).stroke(Theme.line2))
        }
    }
}

struct DividerRow<Label: View>: View {
    @ViewBuilder var label: Label
    var body: some View {
        HStack(spacing: 10) {
            Rectangle().fill(Color.white.opacity(0.07)).frame(height: 1)
            label.font(Theme.ui(12)).foregroundStyle(Theme.muted2).fixedSize()
            Rectangle().fill(Color.white.opacity(0.07)).frame(height: 1)
        }
    }
}

struct ReplyView: View {
    @Environment(AppModel.self) private var model
    let reply: Reply
    let name: String
    var running = false
    var waitingOn: Set<String> = []
    @State private var showThinking = false
    @State private var showSteps = false

    private enum StepState { case done, error, waiting, running, skipped }
    private func state(_ s: Step) -> StepState {
        if s.res != nil { return s.err ? .error : .done }
        if waitingOn.contains(s.id) { return .waiting }
        return running ? .running : .skipped
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            ReplyHeader(name: name, trailing: Clock.short(reply.endAt))
            ForEach(reply.notes, id: \.self) { Text($0).font(Theme.ui(12)).foregroundStyle(Theme.dim) }
            let thinking = reply.thinking.joined(separator: "\n\n").trimmingCharacters(in: .whitespacesAndNewlines)
            if !thinking.isEmpty {
                Button { showThinking.toggle() } label: {
                    Text("◇ \(showThinking ? "Hide" : "Show") reasoning").font(Theme.ui(12)).foregroundStyle(Theme.muted2)
                }.buttonStyle(.plain)
                if showThinking {
                    Text(thinking).font(Theme.ui(13.5)).foregroundStyle(Theme.muted2).textSelection(.enabled)
                        .padding(.leading, 14).overlay(alignment: .leading) { Rectangle().fill(Theme.line3).frame(width: 1) }
                }
            }
            if !reply.steps.isEmpty { steps }
            ForEach(reply.handoffs, id: \.self) { h in
                Text("↳ \(h)").font(Theme.ui(12)).foregroundStyle(Theme.muted)
                    .padding(.horizontal, 10).padding(.vertical, 3)
                    .overlay(Capsule().stroke(Theme.line2))
            }
            if !reply.texts.isEmpty {
                Text(highlightMentions(markdown(reply.texts.joined(separator: "\n\n")), bots: model.sidebar.bots)).font(Theme.ui(15.5)).lineSpacing(3)
                    .foregroundStyle(Theme.text2).textSelection(.enabled)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private var steps: some View {
        let states = reply.steps.map(state)
        let tools = Array(NSOrderedSet(array: reply.steps.map(\.tool))) as? [String] ?? []
        let n = reply.steps.count
        let label: String; let icon: String; let color: Color
        if states.contains(where: { $0 == .waiting }) { label = "Waiting for you · \(tools.joined(separator: ", "))"; icon = "●"; color = Theme.amber }
        else if states.contains(where: { $0 == .running }) { label = "Running \(n) step\(n > 1 ? "s" : "") · \(tools.joined(separator: ", "))"; icon = "●"; color = Theme.green }
        else if states.contains(where: { $0 == .error || $0 == .skipped }) { label = "Ran \(n) step\(n > 1 ? "s" : "") · \(tools.joined(separator: ", "))"; icon = "!"; color = Theme.amber }
        else { label = "Ran \(n) step\(n > 1 ? "s" : "") · \(tools.joined(separator: ", "))"; icon = "✓"; color = Theme.green }

        return VStack(alignment: .leading, spacing: 0) {
            Button { showSteps.toggle() } label: {
                HStack(spacing: 8) {
                    Text(icon).foregroundStyle(color)
                    Text(label).foregroundStyle(Theme.muted).lineLimit(1)
                    Spacer()
                    Text(showSteps ? "hide" : "details").font(Theme.mono(10.5)).foregroundStyle(Theme.dim2)
                }
                .font(Theme.ui(12.5)).padding(.horizontal, 12).padding(.vertical, 8).contentShape(Rectangle())
            }.buttonStyle(.plain)
            if showSteps {
                Rectangle().fill(Theme.line).frame(height: 1)
                VStack(alignment: .leading, spacing: 0) {
                    ForEach(Array(reply.steps.enumerated()), id: \.element.id) { i, s in
                        let st = states[i]
                        HStack(alignment: .firstTextBaseline, spacing: 10) {
                            Text(s.tool).foregroundStyle(Theme.amber).frame(width: 62, alignment: .leading)
                            Text(s.arg).foregroundStyle(Theme.text2).lineLimit(1).truncationMode(.tail)
                            Spacer(minLength: 4)
                            Text(st == .waiting ? (s.tool == "ask you" ? "waiting for your answer" : "needs your approval")
                                 : st == .running ? "running…" : st == .skipped ? "not run" : (s.res ?? ""))
                                .foregroundStyle(st == .error ? Theme.red : st == .waiting ? Theme.amber : Theme.dim)
                                .lineLimit(1).frame(maxWidth: 200, alignment: .trailing)
                        }
                        .font(Theme.mono(12)).padding(.horizontal, 12).padding(.vertical, 5)
                        .help(s.full)
                    }
                }.padding(.vertical, 6)
            }
        }
        .background(Theme.s1, in: RoundedRectangle(cornerRadius: 9, style: .continuous))
        .overlay(RoundedRectangle(cornerRadius: 9, style: .continuous).stroke(Color.white.opacity(0.07)))
    }
}

struct LiveReplyView: View {
    @Environment(AppModel.self) private var model
    let live: LiveState
    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 8) {
                Tile(name: live.name, size: 20, radius: 5, font: 8.5)
                Text(live.name).font(Theme.ui(13, .semibold))
                Text("working…").font(Theme.ui(11.5)).foregroundStyle(Theme.green)
            }
            if !live.thought.isEmpty {
                Text(live.thought).font(Theme.ui(13.5)).foregroundStyle(Theme.muted2).padding(.leading, 14)
                    .overlay(alignment: .leading) { Rectangle().fill(Theme.line3).frame(width: 1) }
            }
            ForEach(Array(live.tools.enumerated()), id: \.offset) { _, t in
                Text("⚙ \(t)…").font(Theme.mono(12)).foregroundStyle(Theme.muted2)
            }
            if !live.text.isEmpty { Text(highlightMentions(markdown(live.text), bots: model.sidebar.bots)).font(Theme.ui(15.5)).foregroundStyle(Theme.text2) }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }
}

struct ApprovalCard: View {
    @Environment(AppModel.self) private var model
    let p: Pending
    let who: String
    @State private var answer = ""
    @State private var busy = false

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            if p.kind == "question" {
                Text("\(who) has a question").font(Theme.ui(12)).foregroundStyle(Theme.amber)
                Text(p.reason).foregroundStyle(Theme.text)
                HStack {
                    TextField("Your answer", text: $answer).textFieldStyle(.roundedBorder).onSubmit(submit)
                    Button("Answer", action: submit).buttonStyle(.borderedProminent).disabled(busy || answer.isEmpty)
                }
            } else {
                Text("\(who) wants to run \(p.toolName) · \(p.reason)").font(Theme.ui(12)).foregroundStyle(Theme.amber)
                Text(p.toolName == "bash" ? (p.toolInput["command"]?.string ?? "") : p.toolInput.compact)
                    .font(Theme.mono(12.5)).foregroundStyle(Theme.text2).textSelection(.enabled)
                HStack(spacing: 8) {
                    Button("Approve") { act(true) }.buttonStyle(.borderedProminent).tint(Theme.text).foregroundStyle(Theme.bg)
                    Button("Deny", role: .destructive) { act(false) }.buttonStyle(.bordered)
                }.disabled(busy)
            }
        }
        .padding(.horizontal, 14).padding(.vertical, 12)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Color(hex: 0x2a2418), in: RoundedRectangle(cornerRadius: 10, style: .continuous))
        .overlay(RoundedRectangle(cornerRadius: 10, style: .continuous).stroke(Color(hex: 0x6b5629)))
    }

    private func act(_ approve: Bool) { busy = true; Task { await model.decide(p, approve: approve) } }
    private func submit() {
        let t = answer.trimmingCharacters(in: .whitespaces)
        guard !t.isEmpty else { return }
        busy = true; Task { await model.answer(p, t) }
    }
}

struct NoticeRow: View {
    let notice: Notice
    var body: some View {
        Text(notice.text).font(Theme.ui(12)).foregroundStyle(notice.error ? Theme.red : Theme.dim)
            .multilineTextAlignment(.center).frame(maxWidth: .infinity)
    }
}

/// One rendered transcript item.
struct ItemView: View {
    let item: Item
    let botName: String
    var running = false
    var waitingOn: Set<String> = []
    var body: some View {
        switch item {
        case .user(_, let text, let at): UserBubble(text: text, at: at)
        case .peer(_, let from, let text, let at): PeerView(from: from, to: botName, text: text, at: at)
        case .divider(_, let text): DividerRow { Text(text) }
        case .reply(let r): ReplyView(reply: r, name: botName, running: running, waitingOn: waitingOn)
        }
    }
}
