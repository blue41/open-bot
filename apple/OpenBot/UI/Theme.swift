import SwiftUI

extension Color {
    init(hex: UInt32, opacity: Double = 1) {
        self.init(.sRGB, red: Double((hex >> 16) & 0xff) / 255, green: Double((hex >> 8) & 0xff) / 255,
                  blue: Double(hex & 0xff) / 255, opacity: opacity)
    }
}

/// The "Shadow Redesign" palette (warm near-black), shared with the web UI.
enum Theme {
    static let bg = Color(hex: 0x151413), side = Color(hex: 0x111110)
    static let s1 = Color(hex: 0x181716), s2 = Color(hex: 0x1a1918), s3 = Color(hex: 0x1c1b19)
    static let s4 = Color(hex: 0x201f1c), s5 = Color(hex: 0x24221f)
    static let line = Color.white.opacity(0.06), line2 = Color.white.opacity(0.08), line3 = Color.white.opacity(0.1)
    static let text = Color(hex: 0xecebe8), text2 = Color(hex: 0xd9d7d3)
    static let muted = Color(hex: 0xa19d97), muted2 = Color(hex: 0x8e8a84), dim = Color(hex: 0x75716b), dim2 = Color(hex: 0x5d5a55)
    static let green = Color(hex: 0x6fd39a), amber = Color(hex: 0xebbd6c), red = Color(hex: 0xef7d6c)

    /// Sizes in the views are the web design's px values; this maps them to the platform. iPhone body
    /// text is 17pt (vs the design's ~15px), and it follows the user's Dynamic Type setting.
    static var scale: CGFloat {
        #if os(iOS)
        return 1.15 * UIFontMetrics.default.scaledValue(for: 100) / 100
        #else
        return 1.1
        #endif
    }
    static func ui(_ size: CGFloat, _ weight: Font.Weight = .regular) -> Font { .system(size: size * scale, weight: weight) }
    static func mono(_ size: CGFloat, _ weight: Font.Weight = .regular) -> Font { .system(size: size * scale, weight: weight, design: .monospaced) }

    static func statusColor(_ status: String) -> Color {
        switch status {
        case "running": return green
        case "awaiting_approval", "awaiting_user": return amber
        case "error": return red
        default: return dim
        }
    }
    static func statusText(_ status: String) -> String {
        ["idle": "Idle", "running": "Working", "awaiting_approval": "Needs approval",
         "awaiting_user": "Has a question", "error": "Error"][status] ?? status
    }
}

/// Square monogram tile; hue hashed from the name exactly like the web UI.
struct Tile: View {
    let name: String
    var size: CGFloat = 28
    var radius: CGFloat = 7
    var font: CGFloat = 10.5

    private static let hues: [Double] = [250, 75, 25, 195, 140, 300, 340, 110]
    static func hue(_ name: String) -> Double {
        var h: UInt32 = 0
        for c in name.utf16 { h = h &* 31 &+ UInt32(c) }
        return hues[Int(h % UInt32(hues.count))]
    }
    static func monogram(_ name: String) -> String {
        let w = name.split(whereSeparator: \.isWhitespace)
        if w.count >= 2 { return (String(w[0].prefix(1)) + String(w[1].prefix(1))).uppercased() }
        return String((w.first ?? "?").prefix(2)).uppercased()
    }

    var body: some View {
        let h = Tile.hue(name) / 360
        RoundedRectangle(cornerRadius: radius * Theme.scale, style: .continuous)
            .fill(Color(hue: h, saturation: 0.32, brightness: 0.30))
            .frame(width: size * Theme.scale, height: size * Theme.scale)
            .overlay(Text(Tile.monogram(name)).font(Theme.mono(font, .medium))
                .foregroundStyle(Color(hue: h, saturation: 0.30, brightness: 0.93)))
            .accessibilityLabel(name)
    }
}

struct StatusDot: View {
    let color: Color
    var pulsing = false
    var size: CGFloat = 6
    @State private var dim = false
    var body: some View {
        Circle().fill(color).frame(width: size * Theme.scale, height: size * Theme.scale)
            .opacity(pulsing && dim ? 0.35 : 1)
            .onAppear { if pulsing { withAnimation(.easeInOut(duration: 0.65).repeatForever()) { dim = true } } }
    }
}

struct TagLabel: View {
    let text: String
    var body: some View {
        Text(text).font(Theme.mono(9.5, .medium)).padding(.horizontal, 5).padding(.vertical, 1)
            .background(Theme.s5, in: RoundedRectangle(cornerRadius: 4)).foregroundStyle(Theme.muted)
            .fixedSize()
    }
}

struct SectionLabel: View {
    let text: String
    var body: some View { Text(text.uppercased()).font(Theme.mono(10.5, .medium)).kerning(0.8).foregroundStyle(Theme.dim) }
}

/// Inline markdown (bold, italic, code, links) with whitespace preserved.
func markdown(_ s: String) -> AttributedString {
    (try? AttributedString(markdown: s, options: .init(interpretedSyntax: .inlineOnlyPreservingWhitespace))) ?? AttributedString(s)
}

/// @mentions as chips in the color of the bot's tile (like the web UI's `highlightMentions`).
/// Skips inline code; longest names win, so "@Ann Lee" isn't cut short by "@Ann".
func highlightMentions(_ text: AttributedString, bots: [Bot]) -> AttributedString {
    guard !bots.isEmpty, text.characters.contains("@") else { return text }
    let allWords = ["everyone", "all"]
    let names = (bots.map(\.name) + allWords).sorted { $0.count > $1.count }
    var out = text
    var taken: [Range<AttributedString.Index>] = []
    for name in names {
        var from = out.startIndex
        while from < out.endIndex, let r = out[from...].range(of: "@" + name, options: .caseInsensitive) {
            from = r.upperBound
            if r.upperBound < out.endIndex {
                let next = out.characters[r.upperBound]
                if next.isLetter || next.isNumber || next == "_" || next == "-" { continue }
            }
            if taken.contains(where: { $0.overlaps(r) }) { continue }
            if out[r].runs.contains(where: { $0.inlinePresentationIntent?.contains(.code) == true }) { continue }
            taken.append(r)
            if allWords.contains(name) {
                out[r].foregroundColor = Theme.amber
                out[r].backgroundColor = Theme.amber.opacity(0.14)
            } else {
                let bot = bots.first { $0.name.caseInsensitiveCompare(name) == .orderedSame }
                let h = Tile.hue(bot?.name ?? name) / 360
                out[r].foregroundColor = Color(hue: h, saturation: 0.30, brightness: 0.93)
                out[r].backgroundColor = Color(hue: h, saturation: 0.32, brightness: 0.30)
            }
            for run in out[r].runs {
                out[run.range].inlinePresentationIntent = (run.inlinePresentationIntent ?? []).union(.stronglyEmphasized)
            }
        }
    }
    return out
}

extension View {
    /// Minimum size for sheets and windows on the Mac. iPhone sheets size to the screen.
    @ViewBuilder func macMinSize(width: CGFloat, height: CGFloat) -> some View {
        #if os(macOS)
        frame(minWidth: width, minHeight: height)
        #else
        self
        #endif
    }
}
