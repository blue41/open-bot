import SwiftUI

struct SidebarView: View {
    @Environment(AppModel.self) private var model
    @State private var showNewBot = false
    @State private var showNewGroup = false
    @State private var showSettings = false

    var body: some View {
        @Bindable var model = model
        List(selection: $model.selection) {
            if let main = model.mainBot {
                MainBotCard(bot: main, catalog: model.catalog)
                    .tag(Selection.bot(main.id))
                    .listRowInsets(EdgeInsets(top: 6, leading: 8, bottom: 6, trailing: 8))
                    .listRowBackground(Color.clear)
            }
            Section {
                ForEach(model.specialists) { b in
                    BotRow(bot: b, catalog: model.catalog).tag(Selection.bot(b.id)).listRowBackground(Color.clear)
                }
                if model.specialists.isEmpty { Text("No specialists yet. Add one with +.").font(.system(size: 12)).foregroundStyle(Theme.dim).listRowBackground(Color.clear) }
            } header: { SectionLabel(text: "Specialists") }
            Section {
                ForEach(model.sidebar.groups) { g in
                    GroupRow(group: g).tag(Selection.group(g.id)).listRowBackground(Color.clear)
                }
                if model.sidebar.groups.isEmpty { Text("No group chats yet.").font(.system(size: 12)).foregroundStyle(Theme.dim).listRowBackground(Color.clear) }
            } header: { SectionLabel(text: "Groups") }
        }
        .scrollContentBackground(.hidden)
        .background(Theme.side)
        .navigationTitle("Open Bot")
        #if os(macOS)
        .navigationSplitViewColumnWidth(min: 240, ideal: 268, max: 340)
        .safeAreaInset(edge: .bottom) { footer }
        #endif
        .toolbar {
            ToolbarItem {
                Menu {
                    Button("New specialist…") { showNewBot = true }
                    Button("New group chat…") { showNewGroup = true }
                    Divider()
                    Button("Team memory…") { model.memoryRequest = MemoryRequest(id: "team") }
                    Button("Logins & keys…") { model.secretsOpen = true }
                } label: { Label("New", systemImage: "plus") }
            }
            #if os(iOS)
            ToolbarItem(placement: .topBarLeading) {
                Button { showSettings = true } label: { Label("Settings", systemImage: "gearshape") }
            }
            #endif
        }
        .sheet(isPresented: $showNewBot) { NewBotSheet() }
        .sheet(isPresented: $showNewGroup) { NewGroupSheet() }
        .sheet(isPresented: $showSettings) { ConnectView(asSheet: true) }
        .refreshable { await model.refreshSidebar() }
    }

    #if os(macOS)
    private var footer: some View {
        HStack(spacing: 8) {
            StatusDot(color: model.health?.hasCredentials == true ? Theme.green : Theme.red)
            Text(model.health?.model ?? "").font(Theme.mono(11.5)).foregroundStyle(Theme.muted2)
            Spacer()
            Text(model.health?.authMode == "oauth" ? "claude code" : (model.health?.hasCredentials == true ? "api key" : "no credentials"))
                .font(Theme.mono(11)).foregroundStyle(Theme.dim2)
        }
        .padding(.horizontal, 16).padding(.vertical, 10)
        .background(Theme.side)
        .overlay(alignment: .top) { Rectangle().fill(Theme.line).frame(height: 1) }
    }
    #endif
}

func botStatus(_ b: Bot) -> (String, Color, Bool) {
    if (b.pending ?? 0) > 0 { return ("Waiting on you", Theme.amber, false) }
    if b.busy == true { return ("Working", Theme.green, true) }
    if let r = b.routines, r > 0 { return ("\(r) routine\(r > 1 ? "s" : "")", Theme.green, false) }
    return ("Idle", Theme.dim, false)
}

struct CountBadge: View {
    let n: Int
    var body: some View {
        Text("\(n)").font(Theme.mono(10.5, .semibold)).foregroundStyle(Color(hex: 0x1a1205))
            .padding(.horizontal, 5).frame(minWidth: 18, minHeight: 18).background(Theme.amber, in: Capsule())
    }
}

struct MainBotCard: View {
    let bot: Bot
    let catalog: ModelsCatalog
    var body: some View {
        let (st, color, pulse) = botStatus(bot)
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 10) {
                Tile(name: bot.name, size: 34, radius: 8, font: 12)
                VStack(alignment: .leading, spacing: 2) {
                    Text(bot.name).font(.system(size: 14.5, weight: .semibold)).foregroundStyle(Theme.text)
                    Text("Main · routes to specialists" + (bot.model.map { " · " + catalog.label($0) } ?? ""))
                        .font(.system(size: 11.5)).foregroundStyle(Theme.muted2).lineLimit(1)
                }
                Spacer(minLength: 0)
                if let p = bot.pending, p > 0 { CountBadge(n: p) }
            }
            HStack(spacing: 7) {
                StatusDot(color: color, pulsing: pulse)
                Text(bot.last?.isEmpty == false ? bot.last! : st).font(.system(size: 12.5)).foregroundStyle(Theme.text2).lineLimit(1)
            }
        }
        .padding(14)
        .overlay(RoundedRectangle(cornerRadius: 12, style: .continuous).stroke(Theme.line2))
    }
}

struct BotRow: View {
    let bot: Bot
    let catalog: ModelsCatalog
    var body: some View {
        let (st, color, pulse) = botStatus(bot)
        HStack(spacing: 10) {
            Tile(name: bot.name)
            VStack(alignment: .leading, spacing: 1) {
                HStack(spacing: 6) {
                    Text(bot.name).font(.system(size: 13.5)).foregroundStyle(Theme.text).lineLimit(1)
                    if let m = bot.model { TagLabel(text: catalog.label(m)) }
                    if bot.autonomy == "autonomous" { TagLabel(text: "auto") }
                }
                HStack(spacing: 6) {
                    StatusDot(color: color, pulsing: pulse)
                    Text(st).font(.system(size: 11.5)).foregroundStyle(Theme.muted2).lineLimit(1)
                }
            }
            Spacer(minLength: 0)
            if let p = bot.pending, p > 0 { CountBadge(n: p) }
        }
        .padding(.vertical, 3)
    }
}

struct GroupRow: View {
    let group: GroupSummary
    var body: some View {
        HStack(spacing: 10) {
            LazyVGrid(columns: [GridItem(.fixed(13), spacing: 2), GridItem(.fixed(13), spacing: 2)], spacing: 2) {
                ForEach(Array(group.members.prefix(4).enumerated()), id: \.offset) { _, n in Tile(name: n, size: 13, radius: 3, font: 5.5) }
            }.frame(width: 28, height: 28)
            VStack(alignment: .leading, spacing: 1) {
                Text(group.name).font(.system(size: 13.5)).foregroundStyle(Theme.text).lineLimit(1)
                Text(group.last?.isEmpty == false ? group.last! : group.members.joined(separator: ", "))
                    .font(.system(size: 11.5)).foregroundStyle(Theme.muted2).lineLimit(1)
            }
            Spacer(minLength: 0)
            if group.pending > 0 { CountBadge(n: group.pending) } else if group.busy { StatusDot(color: Theme.green, pulsing: true) }
        }
        .padding(.vertical, 3)
    }
}
