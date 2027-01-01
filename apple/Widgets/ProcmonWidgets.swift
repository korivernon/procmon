// Home Screen (and Lock Screen) widgets: the 5-hour window, today and the week, refreshed from procmon every ~15
// minutes with the app's token; the last glance the app saw draws them when procmon can't be reached.
import ActivityKit
import Charts
import SwiftUI
import WidgetKit

@main
struct ProcmonWidgets: WidgetBundle {
    var body: some Widget {
        WindowWidget()
        WindowLiveActivity()
        JobLiveActivity()
    }
}

struct GlanceEntry: TimelineEntry {
    var date: Date
    var glance: Glance?
    var signedOut = false
}

struct Provider: TimelineProvider {
    func placeholder(in context: Context) -> GlanceEntry { GlanceEntry(date: Date(), glance: .sample) }

    func getSnapshot(in context: Context, completion: @escaping (GlanceEntry) -> Void) {
        completion(GlanceEntry(date: Date(), glance: context.isPreview ? .sample : (Shared.lastGlance ?? .sample)))
    }

    func getTimeline(in context: Context, completion: @escaping (Timeline<GlanceEntry>) -> Void) {
        Task {
            var entry = GlanceEntry(date: Date(), glance: Shared.lastGlance, signedOut: Keychain.token == nil)
            if Keychain.token != nil, let g = try? await API.glance() { entry.glance = g }
            // every 15 minutes; sooner when the window resets so the ring empties on time
            var next = Date().addingTimeInterval(15 * 60)
            if let r = entry.glance?.resetDate, r > Date(), r < next { next = r.addingTimeInterval(60) }
            completion(Timeline(entries: [entry], policy: .after(next)))
        }
    }
}

struct WindowWidget: Widget {
    var body: some WidgetConfiguration {
        StaticConfiguration(kind: "procmon.window", provider: Provider()) { e in
            WindowWidgetView(e: e)
                .containerBackground(for: .widget) { PM.bg }
                .widgetURL(URL(string: "procmon://claude"))
        }
        .configurationDisplayName("Claude Code window")
        .description("The 5-hour window, today and this week.")
        .supportedFamilies([.systemSmall, .systemMedium, .systemLarge, .accessoryCircular, .accessoryRectangular, .accessoryInline])
    }
}

struct WindowWidgetView: View {
    var e: GlanceEntry
    @Environment(\.widgetFamily) private var family

    var body: some View {
        if let g = e.glance {
            switch family {
            case .systemSmall: small(g)
            case .systemMedium: medium(g)
            case .systemLarge: large(g)
            case .accessoryCircular: circular(g)
            case .accessoryRectangular: rectangular(g)
            default: Text("Claude \(Fmt.pct(g.window.pct)) · \(Fmt.money(g.window.used))")
            }
        } else {
            VStack(spacing: 8) {
                PulseMark(size: 20)
                Text(e.signedOut ? "Open procmon to sign in" : "Waiting for procmon").font(.caption).foregroundStyle(PM.muted)
                    .multilineTextAlignment(.center)
            }
        }
    }

    private func ring(_ g: Glance, size: CGFloat, line: CGFloat, font: Font) -> some View {
        ZStack {
            WindowRing(pct: g.window.pct, projected: g.window.projected_pct, hit: g.window.hit, line: line)
            VStack(spacing: -1) {
                Text(Fmt.pct(g.window.pct)).font(font).monospacedDigit().foregroundStyle(PM.text)
                    .minimumScaleFactor(0.6).lineLimit(1)
                Text(g.window.open ? "of limit" : "idle").font(.system(size: 9)).foregroundStyle(PM.muted)
            }
        }
        .frame(width: size, height: size)
    }

    private func resets(_ g: Glance) -> some View {
        Group {
            if g.window.open, let r = g.resetDate, r > Date() {
                (Text("Resets ") + Text(r, style: .relative))
            } else {
                Text("No window open")
            }
        }
        .font(.caption2).foregroundStyle(PM.muted).lineLimit(1)
    }

    private func small(_ g: Glance) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack {
                ring(g, size: 74, line: 9, font: .system(size: 20, weight: .bold, design: .rounded))
                Spacer(minLength: 0)
            }
            Text("\(Fmt.money(g.window.used)) of ~\(Fmt.money(g.window.limit))").font(.caption.weight(.semibold))
                .foregroundStyle(PM.text).monospacedDigit().lineLimit(1).minimumScaleFactor(0.7)
            resets(g)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
    }

    private func figures(_ g: Glance) -> some View {
        VStack(alignment: .leading, spacing: 7) {
            row("Today", Fmt.money(g.today.total))
            row("7 days", Fmt.money(g.week.total), Fmt.change(g.week.change))
            row("30 days", Fmt.money(g.last30.total))
        }
    }

    private func row(_ label: String, _ value: String, _ note: String = "") -> some View {
        HStack(alignment: .firstTextBaseline) {
            Text(label).font(.caption).foregroundStyle(PM.muted)
            Spacer()
            if !note.isEmpty { Text(note).font(.system(size: 9)).foregroundStyle(PM.faint) }
            Text(value).font(.subheadline.weight(.semibold)).monospacedDigit().foregroundStyle(PM.text)
        }
    }

    private func medium(_ g: Glance) -> some View {
        HStack(spacing: 16) {
            VStack(alignment: .leading, spacing: 6) {
                ring(g, size: 86, line: 10, font: .system(size: 22, weight: .bold, design: .rounded))
                resets(g)
            }
            VStack(alignment: .leading, spacing: 8) {
                HStack {
                    Text("Claude Code").font(.caption.weight(.semibold)).foregroundStyle(PM.text)
                    Spacer()
                    Text("\(Fmt.money(g.window.used)) / \(Fmt.money(g.window.limit))").font(.caption2)
                        .foregroundStyle(PM.muted).monospacedDigit()
                }
                figures(g)
            }
        }
    }

    private func large(_ g: Glance) -> some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack(spacing: 6) {
                PulseMark(size: 13)
                Text("procmon").font(.caption.weight(.semibold)).foregroundStyle(PM.muted)
                Spacer()
                Text("as of \(Fmt.time(g.updatedDate))").font(.caption2).foregroundStyle(PM.faint)
            }
            medium(g)
            VStack(alignment: .leading, spacing: 6) {
                Text("LAST 7 DAYS").font(.system(size: 9, weight: .semibold)).tracking(0.8).foregroundStyle(PM.muted)
                Chart {
                    ForEach(g.days) { d in
                        BarMark(x: .value("Day", d.label), y: .value("Claude Code", d.cc)).foregroundStyle(PM.accent)
                        BarMark(x: .value("Day", d.label), y: .value("Apps", d.apps)).foregroundStyle(PM.apps)
                    }
                }
                .chartXAxis {
                    AxisMarks { v in
                        AxisValueLabel { if let s = v.as(String.self) { Text(s.prefix(3)).font(.system(size: 10)).foregroundStyle(PM.muted) } }
                    }
                }
                .chartYAxis(.hidden)
            }
            HStack {
                Key(color: PM.accent, label: "Claude Code \(Fmt.money(g.last30.cc)) / 30d")
                Spacer()
                Key(color: PM.apps, label: "Apps \(Fmt.money(g.last30.apps))")
            }
        }
    }

    private func circular(_ g: Glance) -> some View {
        Gauge(value: min(g.window.pct, 100), in: 0...100) {
            Text("CC")
        } currentValueLabel: {
            Text("\(Int(g.window.pct))").monospacedDigit()
        }
        .gaugeStyle(.accessoryCircular)
    }

    private func rectangular(_ g: Glance) -> some View {
        VStack(alignment: .leading, spacing: 1) {
            Text("Claude \(Fmt.pct(g.window.pct)) · \(Fmt.money(g.window.used))").font(.headline).lineLimit(1)
            if g.window.open, let r = g.resetDate { (Text("Resets ") + Text(r, style: .time)).font(.caption) }
            Text("Today \(Fmt.money(g.today.total)) · 7d \(Fmt.money(g.week.total))").font(.caption).lineLimit(1)
        }
    }
}

// ---- the Live Activity --------------------------------------------------------------------------------------------

struct WindowLiveActivity: Widget {
    var body: some WidgetConfiguration {
        ActivityConfiguration(for: WindowAttributes.self) { ctx in
            LockScreenWindow(s: ctx.state, stale: ctx.isStale)
                .activityBackgroundTint(PM.bg.opacity(0.92))
                .activitySystemActionForegroundColor(PM.text)
                .widgetURL(URL(string: "procmon://claude"))
        } dynamicIsland: { ctx in
            let s = ctx.state
            let color = PM.level(s.pct, hit: s.hit)
            return DynamicIsland {
                DynamicIslandExpandedRegion(.leading) {
                    HStack(spacing: 8) {
                        WindowRing(pct: s.pct, projected: s.projected, hit: s.hit, line: 5).frame(width: 34, height: 34)
                        VStack(alignment: .leading, spacing: 0) {
                            Text(Fmt.pct(s.pct)).font(.title3.weight(.bold)).monospacedDigit()
                            Text("of limit").font(.caption2).foregroundStyle(.secondary)
                        }
                    }
                    .padding(.leading, 4)
                }
                DynamicIslandExpandedRegion(.trailing) {
                    VStack(alignment: .trailing, spacing: 0) {
                        Text(Fmt.money(s.used)).font(.title3.weight(.bold)).monospacedDigit()
                        Text("of ~\(Fmt.money(s.limit))").font(.caption2).foregroundStyle(.secondary)
                    }
                    .padding(.trailing, 4)
                }
                DynamicIslandExpandedRegion(.bottom) {
                    HStack {
                        (Text("Resets ") + Text(s.resetDate, style: .relative)).font(.caption)
                        Spacer()
                        Text(s.projected > 0 ? "Pace → \(Fmt.pct(s.projected))" : "Today \(Fmt.money(s.today))")
                            .font(.caption).foregroundStyle(s.projected >= 100 ? PM.amber : .secondary)
                    }
                    .padding(.horizontal, 6)
                }
            } compactLeading: {
                WindowRing(pct: s.pct, hit: s.hit, line: 3).frame(width: 16, height: 16)
            } compactTrailing: {
                Text(Fmt.pct(s.pct)).font(.caption.weight(.semibold)).monospacedDigit().foregroundStyle(color)
            } minimal: {
                WindowRing(pct: s.pct, hit: s.hit, line: 3).frame(width: 16, height: 16)
            }
            .widgetURL(URL(string: "procmon://claude"))
            .keylineTint(color)
        }
    }
}

struct LockScreenWindow: View {
    var s: WindowAttributes.ContentState
    var stale = false

    var body: some View {
        HStack(spacing: 14) {
            ZStack {
                WindowRing(pct: s.pct, projected: s.projected, hit: s.hit, line: 7)
                Text(Fmt.pct(s.pct)).font(.system(size: 15, weight: .bold, design: .rounded)).monospacedDigit()
                    .foregroundStyle(PM.text)
            }
            .frame(width: 58, height: 58)
            VStack(alignment: .leading, spacing: 4) {
                HStack(spacing: 6) {
                    PulseMark(size: 11)
                    Text("Claude Code window").font(.caption.weight(.semibold)).foregroundStyle(PM.muted)
                }
                Text("\(Fmt.money(s.used)) of ~\(Fmt.money(s.limit))").font(.headline).monospacedDigit().foregroundStyle(PM.text)
                (Text("Resets at \(Fmt.time(s.resetDate))").foregroundStyle(PM.muted)
                 + Text(s.projected > 0 ? " · pace \(Fmt.pct(s.projected))" : "")
                    .foregroundStyle(s.projected >= 100 ? PM.amber : PM.muted))
                .font(.caption).lineLimit(1)
            }
            Spacer(minLength: 0)
            VStack(alignment: .trailing, spacing: 2) {
                Text("Today").font(.caption2).foregroundStyle(PM.faint)
                Text(Fmt.money(s.today)).font(.subheadline.weight(.semibold)).monospacedDigit().foregroundStyle(PM.text)
                if stale { Text("not updated").font(.caption2).foregroundStyle(PM.amber) }
            }
        }
        .padding(16)
        .background(PM.bg)          // dark in light mode too: the text is drawn for it
    }
}

#Preview("Medium", as: .systemMedium) { WindowWidget() } timeline: { GlanceEntry(date: .now, glance: .sample) }
#Preview("Large", as: .systemLarge) { WindowWidget() } timeline: { GlanceEntry(date: .now, glance: .sample) }
#Preview("Lock Screen", as: .content, using: WindowAttributes(windowStart: 0)) { WindowLiveActivity() } contentStates: {
    WindowAttributes.ContentState(Glance.sample)
}
