// procmon's look, from the web app (templates/base.html) and its logo: near-black panels, a blue accent, the
// heartbeat line from the icon -- red dot, green pulse, amber dot -- as the motif. The ring is the 5-hour window.
import SwiftUI

enum PM {
    static let bg = Color(hex: 0x0B0D12)
    static let bgSoft = Color(hex: 0x10131A)
    static let card = Color(hex: 0x141821)
    static let card2 = Color(hex: 0x1A1F2A)
    static let sunken = Color(hex: 0x0D1016)
    static let text = Color(hex: 0xE9EBF1)
    static let muted = Color(hex: 0x8E97A9)
    static let faint = Color(hex: 0x5F6778)
    static let accent = Color(hex: 0x5B8CFF)
    static let green = Color(hex: 0x30D158)
    static let red = Color(hex: 0xFF5A4F)
    static let amber = Color(hex: 0xFFB020)
    static let apps = Color(hex: 0xB07CFF)      // apps' own AI spend, beside Claude Code's blue

    /// The ring's color: green with room, amber past 70%, red at the limit.
    static func level(_ pct: Double, hit: Bool = false) -> Color {
        hit || pct >= 95 ? red : pct >= 70 ? amber : green
    }
    static func status(_ s: String) -> Color {
        switch s.lowercased() {
        case "green", "running", "healthy", "active": return green
        case "red", "crashed", "down", "inactive", "error": return red
        case "amber", "yellow", "degraded", "starting": return amber
        default: return faint
        }
    }
}

extension Color {
    init(hex: UInt32, opacity: Double = 1) {
        self.init(.sRGB, red: Double((hex >> 16) & 0xFF) / 255, green: Double((hex >> 8) & 0xFF) / 255,
                  blue: Double(hex & 0xFF) / 255, opacity: opacity)
    }
}

/// The heartbeat line from procmon's icon.
struct Pulse: Shape {
    func path(in r: CGRect) -> Path {
        var p = Path()
        let y = r.midY, w = r.width, h = r.height
        p.move(to: CGPoint(x: r.minX, y: y))
        p.addLine(to: CGPoint(x: r.minX + w * 0.30, y: y))
        p.addLine(to: CGPoint(x: r.minX + w * 0.40, y: r.minY + h * 0.05))
        p.addLine(to: CGPoint(x: r.minX + w * 0.52, y: r.maxY - h * 0.05))
        p.addLine(to: CGPoint(x: r.minX + w * 0.60, y: y))
        p.addLine(to: CGPoint(x: r.maxX, y: y))
        return p
    }
}

struct PulseMark: View {
    var size: CGFloat = 28
    var body: some View {
        HStack(spacing: 0) {
            Circle().fill(PM.red).frame(width: size * 0.22, height: size * 0.22)
            Pulse().stroke(PM.green, style: StrokeStyle(lineWidth: size * 0.11, lineCap: .round, lineJoin: .round))
                .frame(width: size * 1.1, height: size * 0.75)
            Circle().fill(PM.amber).frame(width: size * 0.22, height: size * 0.22)
        }
        .accessibilityHidden(true)
    }
}

/// The 5-hour window as a ring: used so far, with a faint arc out to where the current pace lands.
struct WindowRing: View {
    var pct: Double
    var projected: Double = 0
    var hit = false
    var line: CGFloat = 10

    var body: some View {
        let color = PM.level(pct, hit: hit)
        ZStack {
            Circle().stroke(PM.card2, lineWidth: line)
            if projected > pct {
                Circle().trim(from: 0, to: min(projected, 100) / 100)
                    .stroke(color.opacity(0.22), style: StrokeStyle(lineWidth: line, lineCap: .round))
                    .rotationEffect(.degrees(-90))
            }
            Circle().trim(from: 0, to: max(min(pct, 100), 0.5) / 100)
                .stroke(color, style: StrokeStyle(lineWidth: line, lineCap: .round))
                .rotationEffect(.degrees(-90))
        }
    }
}

/// A rounded panel, procmon's card.
struct Card<Content: View>: View {
    var title: String?
    var trailing: String?
    @ViewBuilder var content: Content

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            if let title {
                HStack(alignment: .firstTextBaseline) {
                    Text(title.uppercased()).font(.caption.weight(.semibold)).tracking(0.8).foregroundStyle(PM.muted)
                    Spacer()
                    if let trailing { Text(trailing).font(.caption).foregroundStyle(PM.faint) }
                }
            }
            content
        }
        .padding(16)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(PM.card, in: RoundedRectangle(cornerRadius: 18, style: .continuous))
        .overlay(RoundedRectangle(cornerRadius: 18, style: .continuous).stroke(Color.white.opacity(0.05)))
    }
}

/// One figure with its label underneath.
struct Stat: View {
    var value: String
    var label: String
    var tint: Color = PM.text
    var body: some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(value).font(.system(.title3, design: .rounded).weight(.semibold)).foregroundStyle(tint)
                .monospacedDigit().lineLimit(1).minimumScaleFactor(0.7)
            Text(label).font(.caption).foregroundStyle(PM.muted).lineLimit(1)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }
}

/// A small legend dot.
struct Key: View {
    var color: Color
    var label: String
    var body: some View {
        HStack(spacing: 5) {
            Circle().fill(color).frame(width: 7, height: 7)
            Text(label).font(.caption2).foregroundStyle(PM.muted)
        }
    }
}
