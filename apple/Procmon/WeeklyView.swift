// The weekly view: this week day by day against last week, the last eight weeks, and where this week's spend went.
import Charts
import SwiftUI

struct WeeklyView: View {
    @State private var w: Weekly?
    @State private var error: String?

    var body: some View {
        ScrollView {
            VStack(spacing: 14) {
                if let w {
                    Card(title: "Last 7 days") {
                        HStack(alignment: .firstTextBaseline) {
                            Text(Fmt.money(w.total)).font(.system(size: 38, weight: .bold, design: .rounded))
                                .foregroundStyle(PM.text).monospacedDigit()
                            if w.prev > 0 {
                                Text(Fmt.change(w.change)).font(.headline)
                                    .foregroundStyle((w.change ?? 0) > 0 ? PM.amber : PM.green)
                            }
                        }
                        Text(w.prev > 0 ? "against \(Fmt.money(w.prev)) the 7 days before" : "")
                            .font(.subheadline).foregroundStyle(PM.muted)
                        HStack {
                            Stat(value: Fmt.money(w.per_day), label: "Per day")
                            Stat(value: Fmt.count(w.cc_responses), label: "Responses")
                            Stat(value: Fmt.count(w.apps_calls), label: "App calls")
                        }
                    }
                    Card(title: "Day by day") {
                        DayBars(days: w.days.map { ($0.label, $0.cc, $0.apps) }, height: 170)
                        HStack { Key(color: PM.accent, label: "Claude Code"); Key(color: PM.apps, label: "Apps") }
                    }
                    Card(title: "Week by week", trailing: "Mon–Sun") {
                        Chart(w.weeks) { k in
                            BarMark(x: .value("Week", k.label), y: .value("Spend", k.total))
                                .foregroundStyle(k.id == w.weeks.last?.id ? PM.accent : PM.accent.opacity(0.45))
                                .annotation(position: .top) {
                                    Text(Fmt.money(k.total)).font(.system(size: 9)).foregroundStyle(PM.muted)
                                }
                        }
                        .chartYAxis(.hidden)
                        .frame(height: 170)
                        if let last = w.weeks.last, last.days < 7 {
                            Text("This week has \(last.days) day\(last.days == 1 ? "" : "s") so far.")
                                .font(.caption).foregroundStyle(PM.faint)
                        }
                    }
                    Card(title: "Where it went") {
                        ForEach(w.projects) { p in
                            HStack {
                                Text(p.name).font(.subheadline).foregroundStyle(PM.text)
                                Spacer()
                                Text(Fmt.money(p.total)).font(.subheadline).monospacedDigit().foregroundStyle(PM.text)
                                Text(w.total > 0 ? Fmt.pct(p.total / w.total * 100) : "").font(.caption)
                                    .foregroundStyle(PM.faint).frame(width: 38, alignment: .trailing)
                            }
                        }
                    }
                } else {
                    Placeholder(error: error) { await load() }
                }
            }
            .padding(16)
            .frame(maxWidth: 720).frame(maxWidth: .infinity)
        }
        .background(PM.bg)
        .navigationTitle("Weekly")
        .refreshable { await load() }
        .task { await load() }
    }

    private func load() async {
        do { w = try await API.get("/api/app/weekly", timeout: 30); error = nil }
        catch { self.error = (error as? APIError)?.message ?? "Can't reach procmon." }
    }
}
