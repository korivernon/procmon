// The AI tab -- procmon's /ai page: the 5-hour window ring, today / this week / 30 days, Claude Code at API rates
// against the apps' own AI calls, spend by day, the projects and models behind it, and the week in progress.
import Charts
import SwiftUI

struct AIView: View {
    @EnvironmentObject var model: AppModel
    @State private var range = "30d"
    @State private var overview: AIOverview?
    @State private var error: String?
    @State private var showSettings = false

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(spacing: 14) {
                    ScreenHeader(title: "AI", sub: model.glance.map { "Updated \(Fmt.time($0.updatedDate))" }) { showSettings = true }
                    LimitCard(onlyTripped: true)
                    if let g = model.glance {
                        WindowCard(g: g).onTapGesture { model.tab = .claude }
                        if let w = g.week_limit { weekLimit(w) }
                        figures(g)
                        Button { model.showWeekly = true } label: { weekCard(g) }.buttonStyle(.plain)
                    } else {
                        Placeholder(error: model.error) { await model.refresh() }
                    }
                    apiCard
                    rangeSection
                }
                .padding(.horizontal, 16).padding(.bottom, 24)
                .frame(maxWidth: 720).frame(maxWidth: .infinity)
            }
            .background(PM.bg)
            .refreshable { await model.refresh(); await load() }
            .navigationDestination(isPresented: $model.showWeekly) { WeeklyView() }
            .sheet(isPresented: $showSettings) { SettingsView().environmentObject(model) }
            .task(id: range) { await load() }
        }
    }

    private var apiCard: some View {
        Button { model.usagePart = .api; model.tab = .usage } label: {
            Card {
                HStack(spacing: 12) {
                    Image(systemName: "network").font(.title3).foregroundStyle(PM.apps)
                    VStack(alignment: .leading, spacing: 2) {
                        Text("AI API").font(.headline).foregroundStyle(PM.text)
                        Text("Spend by app and use, and which model each one gets").font(.caption).foregroundStyle(PM.muted)
                    }
                    Spacer()
                    if let g = model.glance {
                        VStack(alignment: .trailing, spacing: 2) {
                            Text(Fmt.spend(g.last30.apps)).font(.headline).foregroundStyle(PM.text).monospacedDigit()
                            Text("30 days").font(.caption).foregroundStyle(PM.faint)
                        }
                    }
                    Image(systemName: "chevron.right").font(.caption.weight(.bold)).foregroundStyle(PM.faint)
                }
            }
        }.buttonStyle(.plain)
    }

    private func load() async {
        do {
            overview = try await API.get("/api/ai/overview?range=\(range)", timeout: 30)
            error = nil
        } catch {
            self.error = (error as? APIError)?.message ?? "Can't reach procmon."
        }
    }

    private func weekLimit(_ w: Glance.WeekLimit) -> some View {
        Card(title: "Claude Code · weekly limit") {
            HStack(alignment: .firstTextBaseline) {
                Text("\(Int(w.pct.rounded()))%").font(.system(size: 28, weight: .bold, design: .rounded))
                    .foregroundStyle(PM.text).monospacedDigit()
                Text("used").font(.subheadline).foregroundStyle(PM.muted)
            }
            ProgressView(value: min(max(w.pct, 0), 100), total: 100).tint(w.pct >= 80 ? PM.amber : PM.accent)
            Text(w.sub).font(.caption).foregroundStyle(PM.muted)
        }
    }

    private func figures(_ g: Glance) -> some View {
        HStack(spacing: 10) {
            Card {
                Stat(value: Fmt.money(g.today.total), label: "Today")
            }
            Card {
                Stat(value: Fmt.money(g.week.total), label: "Last 7 days")
            }
            Card {
                Stat(value: Fmt.money(g.last30.total), label: "Last 30 days")
            }
        }
    }

    private func weekCard(_ g: Glance) -> some View {
        Card(title: "Last 7 days", trailing: g.week.prev > 0 ? "\(Fmt.change(g.week.change)) on the 7 before" : nil) {
            DayBars(days: g.days.map { ($0.label, $0.cc, $0.apps) }, height: 110)
            HStack {
                Key(color: PM.accent, label: "Claude Code")
                Key(color: PM.apps, label: "Apps")
                Spacer()
                HStack(spacing: 3) {
                    Text("Weekly view").font(.caption.weight(.semibold))
                    Image(systemName: "chevron.right").font(.caption2.weight(.bold))
                }.foregroundStyle(PM.accent)
            }
        }
    }

    @ViewBuilder private var rangeSection: some View {
        Picker("Range", selection: $range) {
            Text("7 days").tag("7d"); Text("30 days").tag("30d"); Text("90 days").tag("90d"); Text("All").tag("all")
        }
        .pickerStyle(.segmented)
        .padding(.top, 6)
        if let o = overview {
            Card(title: "Claude Code vs apps", trailing: o.totals.change.map { Fmt.change($0) + " on the period before" }) {
                Text(Fmt.money(o.totals.total)).font(.system(size: 34, weight: .bold, design: .rounded))
                    .foregroundStyle(PM.text).monospacedDigit()
                SplitBar(a: o.totals.cc, b: o.totals.apps)
                HStack {
                    Stat(value: Fmt.money(o.totals.cc), label: "Claude Code at API rates", tint: PM.accent)
                    Stat(value: Fmt.money(o.totals.apps, cents: o.totals.apps < 100), label: "Apps' own AI", tint: PM.apps)
                }
                HStack {
                    Stat(value: Fmt.count(o.totals.cc_responses ?? 0), label: "Responses")
                    Stat(value: Fmt.count(o.totals.apps_calls ?? 0), label: "App calls")
                    Stat(value: Fmt.money(o.totals.per_day ?? 0), label: "Per day")
                }
            }
            Card(title: "By day") {
                DayBars(days: o.series.map { ($0.label, $0.cc, $0.apps) }, height: 160, labels: o.series.count <= 10)
            }
            Card(title: "Projects") {
                let top = Array(o.projects.prefix(10))
                let peak = top.map(\.total).max() ?? 1
                ForEach(top) { p in
                    VStack(alignment: .leading, spacing: 5) {
                        HStack {
                            Text(p.name).font(.subheadline.weight(.medium)).foregroundStyle(PM.text)
                            Spacer()
                            Text(Fmt.money(p.total)).font(.subheadline).monospacedDigit().foregroundStyle(PM.text)
                        }
                        GeometryReader { geo in
                            HStack(spacing: 0) {
                                Rectangle().fill(PM.accent).frame(width: geo.size.width * p.cc / max(peak, 0.01))
                                Rectangle().fill(PM.apps).frame(width: geo.size.width * p.apps / max(peak, 0.01))
                            }.clipShape(Capsule())
                        }.frame(height: 5)
                    }
                }
            }
            Card(title: "Models") {
                ForEach(o.models.prefix(8)) { m in
                    HStack {
                        Circle().fill(m.kind == "cc" ? PM.accent : PM.apps).frame(width: 7, height: 7)
                        Text(m.model).font(.subheadline).foregroundStyle(PM.text).lineLimit(1)
                        Spacer()
                        Text("\(Fmt.count(m.count))").font(.caption).foregroundStyle(PM.faint)
                        Text(Fmt.money(m.cost)).font(.subheadline).monospacedDigit().foregroundStyle(PM.text)
                            .frame(minWidth: 70, alignment: .trailing)
                    }
                }
            }
        } else {
            Placeholder(error: error) { await load() }
        }
    }
}

/// The big ring card: where the current window stands.
struct WindowCard: View {
    var g: Glance
    var body: some View {
        let w = g.window
        Card(title: "Claude Code · 5-hour window", trailing: w.open ? nil : "No window open") {
            HStack(spacing: 18) {
                ZStack {
                    WindowRing(pct: w.pct, projected: w.projected_pct, hit: w.hit, line: 13)
                    VStack(spacing: 0) {
                        Text(Fmt.pct(w.pct)).font(.system(size: 30, weight: .bold, design: .rounded)).monospacedDigit()
                            .foregroundStyle(PM.text)
                        Text("of limit").font(.caption2).foregroundStyle(PM.muted)
                    }
                }
                .frame(width: 118, height: 118)
                VStack(alignment: .leading, spacing: 8) {
                    Text("\(Fmt.money(w.used)) of ~\(Fmt.money(w.limit))")
                        .font(.title3.weight(.semibold)).foregroundStyle(PM.text).monospacedDigit()
                    if let r = g.resetDate, w.open {
                        Label { Text("Resets \(Fmt.time(r))") + Text(" · ") + Text(r, style: .relative) }
                            icon: { Image(systemName: "clock") }
                            .font(.subheadline).foregroundStyle(PM.muted)
                    }
                    if w.open && w.projected_pct > 0 {
                        Label("At this pace: \(Fmt.pct(w.projected_pct))", systemImage: "speedometer")
                            .font(.subheadline).foregroundStyle(w.projected_pct >= 100 ? PM.amber : PM.muted)
                    }
                    if w.hit {
                        Label("Limit reached", systemImage: "exclamationmark.octagon.fill")
                            .font(.subheadline.weight(.semibold)).foregroundStyle(PM.red)
                    }
                }
                Spacer(minLength: 0)
            }
            if !w.sub.isEmpty {
                Text(w.sub).font(.footnote).foregroundStyle(PM.faint).fixedSize(horizontal: false, vertical: true)
            }
        }
    }
}

/// Claude Code (blue) beside the apps (purple), one bar.
struct SplitBar: View {
    var a: Double
    var b: Double
    var body: some View {
        GeometryReader { geo in
            let t = max(a + b, 0.0001)
            HStack(spacing: 2) {
                Rectangle().fill(PM.accent).frame(width: max(geo.size.width * a / t - 1, 0))
                Rectangle().fill(PM.apps).frame(width: max(geo.size.width * b / t - 1, b > 0 ? 3 : 0))
            }
            .clipShape(Capsule())
        }
        .frame(height: 10)
    }
}

/// Stacked bars, Claude Code under the apps.
struct DayBars: View {
    var days: [(String, Double, Double)]
    var height: CGFloat = 140
    var labels = true

    var body: some View {
        Chart {
            ForEach(Array(days.enumerated()), id: \.offset) { i, d in
                BarMark(x: .value("Day", i), y: .value("Claude Code", d.1)).foregroundStyle(PM.accent)
                BarMark(x: .value("Day", i), y: .value("Apps", d.2)).foregroundStyle(PM.apps)
            }
        }
        .chartXAxis {
            AxisMarks(values: Array(days.indices)) { v in
                if labels, let i = v.as(Int.self), i < days.count {
                    AxisValueLabel(collisionResolution: .disabled) {
                        Text(days[i].0.split(separator: " ").first.map(String.init) ?? "").font(.caption2)
                    }
                }
            }
        }
        .chartXScale(domain: -0.6...(Double(max(days.count, 1)) - 0.4))   // room for the last day's label
        .chartYAxis {
            AxisMarks(position: .trailing) { v in
                AxisGridLine().foregroundStyle(PM.card2)
                AxisValueLabel { if let d = v.as(Double.self) { Text(Fmt.axis(d)).font(.caption2) } }
            }
        }
        .frame(height: height)
    }
}
