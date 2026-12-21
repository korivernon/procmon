// The Claude tab -- procmon's /claude pacing page: the window in detail (pace, room left, when the limit comes), the
// advice, how the week went, recent windows, and when in the day the spending happens.
import Charts
import SwiftUI

struct ClaudeView: View {
    @EnvironmentObject var model: AppModel
    @State private var u: ClaudeUsage?
    @State private var error: String?

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(spacing: 14) {
                    ScreenHeader(title: "Claude", sub: "Pacing the 5-hour window")
                    if let g = model.glance { WindowCard(g: g) }
                    if let u {
                        if let p = u.pace, p.open == true { paceCard(p) }
                        if let tip = u.tip, !tip.isEmpty {
                            Card(title: "Tip") { Text(tip).font(.subheadline).foregroundStyle(PM.text) }
                        }
                        if let trend = u.trend, !trend.isEmpty {
                            Card(title: "This week", trailing: u.week?.util.map { "\(Fmt.pct($0)) of the limit used on average" }) {
                                ForEach(trend, id: \.self) { Text($0).font(.subheadline).foregroundStyle(PM.text) }
                            }
                        }
                        if let days = u.days, !days.isEmpty { daysCard(Array(days.suffix(14))) }
                        if let hours = u.hours, hours.count == 24 { hoursCard(hours) }
                        if let ws = u.windows, !ws.isEmpty { windowsCard(Array(ws.prefix(8)), limit: u.limit ?? 0) }   // newest first already
                        if let ms = u.models, !ms.isEmpty {
                            Card(title: "Models") {
                                ForEach(ms.prefix(6)) { m in
                                    HStack {
                                        Text(m.model).font(.subheadline).foregroundStyle(PM.text)
                                        Spacer()
                                        Text(Fmt.money(m.used)).font(.subheadline).monospacedDigit().foregroundStyle(PM.text)
                                    }
                                }
                            }
                        }
                        if let b = u.limit_basis {
                            Text("The limit is an estimate: the \(b).").font(.caption).foregroundStyle(PM.faint)
                                .frame(maxWidth: .infinity, alignment: .leading)
                        }
                    } else {
                        Placeholder(error: error) { await load() }
                    }
                }
                .padding(.horizontal, 16).padding(.bottom, 24)
                .frame(maxWidth: 720).frame(maxWidth: .infinity)
            }
            .background(PM.bg)
            .refreshable { await model.refresh(); await load() }
            .task { await load() }
        }
    }

    private func load() async {
        do { u = try await API.get("/api/claude/usage", timeout: 30); error = nil }
        catch { self.error = (error as? APIError)?.message ?? "Can't reach procmon." }
    }

    private func paceCard(_ p: ClaudeUsage.Pace) -> some View {
        Card(title: "Pace") {
            HStack {
                Stat(value: Fmt.money(p.rate_now ?? 0) + "/h", label: "Right now")
                Stat(value: Fmt.money(p.rate_window ?? 0) + "/h", label: "This window")
                Stat(value: Fmt.money(p.room ?? 0), label: "Room left", tint: (p.room ?? 0) < 10 ? PM.amber : PM.green)
            }
            HStack {
                Stat(value: Fmt.minutes(p.elapsed_min ?? 0), label: "In")
                Stat(value: Fmt.minutes(p.left_min ?? 0), label: "Left")
                Stat(value: "\(p.sessions ?? 0)", label: "Sessions")
            }
            if let at = Fmt.date(p.hit_at) {
                Label("At this pace the limit comes at \(Fmt.time(at))", systemImage: "exclamationmark.triangle.fill")
                    .font(.subheadline).foregroundStyle(PM.amber)
            }
            ForEach(p.advice ?? [], id: \.self) { a in
                HStack(alignment: .top, spacing: 8) {
                    Circle().fill(PM.accent).frame(width: 5, height: 5).padding(.top, 7)
                    Text(a).font(.subheadline).foregroundStyle(PM.text)
                }
            }
        }
    }

    private func daysCard(_ days: [ClaudeUsage.Day]) -> some View {
        Card(title: "Last 14 days", trailing: "red = hit the limit") {
            Chart(days) { d in
                BarMark(x: .value("Day", String(d.day.suffix(5))), y: .value("Used", d.used))
                    .foregroundStyle(d.hits > 0 ? PM.red : PM.accent)
            }
            .chartXAxis {
                AxisMarks { v in AxisValueLabel { if let s = v.as(String.self) { Text(s.suffix(2)).font(.caption2) } } }
            }
            .chartYAxis {
                AxisMarks(position: .trailing) { v in
                    AxisGridLine().foregroundStyle(PM.card2)
                    AxisValueLabel { if let d = v.as(Double.self) { Text(Fmt.axis(d)).font(.caption2) } }
                }
            }
            .frame(height: 150)
        }
    }

    private func hoursCard(_ hours: [Double]) -> some View {
        Card(title: "By hour of day", trailing: "average") {
            Chart(Array(hours.enumerated()), id: \.offset) { h, v in
                BarMark(x: .value("Hour", h), y: .value("Spend", v))
                    .foregroundStyle((h >= 23 || h < 7) ? PM.amber.opacity(0.8) : PM.accent)
            }
            .chartXAxis {
                AxisMarks(values: [0, 6, 12, 18, 23]) { v in
                    AxisValueLabel {
                        if let h = v.as(Int.self) { Text(h == 0 ? "12a" : h == 12 ? "12p" : h < 12 ? "\(h)a" : "\(h - 12)p").font(.caption2) }
                    }
                }
            }
            .chartYAxis(.hidden)
            .frame(height: 110)
            Text("Amber is overnight (11pm–7am): hours a big run before bed can use.")
                .font(.caption).foregroundStyle(PM.faint)
        }
    }

    private func windowsCard(_ ws: [ClaudeUsage.Win], limit: Double) -> some View {
        Card(title: "Recent windows") {
            ForEach(ws) { w in
                HStack(spacing: 12) {
                    WindowRing(pct: w.pct ?? (limit > 0 ? w.used / limit * 100 : 0), hit: w.hit ?? false, line: 4)
                        .frame(width: 26, height: 26)
                    VStack(alignment: .leading, spacing: 1) {
                        if let d = Fmt.date(w.start) {
                            Text(d.formatted(.dateTime.weekday(.abbreviated).hour().minute()))
                                .font(.subheadline).foregroundStyle(PM.text)
                        }
                        if !w.topLine.isEmpty {
                            Text(w.topLine).font(.caption).foregroundStyle(PM.faint).lineLimit(1)
                        }
                    }
                    Spacer()
                    VStack(alignment: .trailing, spacing: 1) {
                        Text(Fmt.money(w.used)).font(.subheadline).monospacedDigit().foregroundStyle(PM.text)
                        if let p = w.pct { Text(Fmt.pct(p)).font(.caption).foregroundStyle(PM.level(p, hit: w.hit ?? false)) }
                    }
                }
            }
        }
    }
}
