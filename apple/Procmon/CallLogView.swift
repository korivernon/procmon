// Call log -- every AI API call: when, what for, where from, what it cost and its share of everything spent (asked 12/26:
// "so i can see what/when the api is called, where from, and how it contributes to the whole"). Same data as the web
// page's Usage › Call log.
import SwiftUI

struct CallLogView: View {
    @State var window: String
    @State private var log: AILog?
    @State private var app: String?
    @State private var slot: AILog.Slot?
    @State private var byCost = false
    @State private var open: Set<String> = []
    @State private var error: String?
    @State private var loadingMore = false

    private static let colors: [Color] = [0x4F7CFF, 0xE0912F, 0x2FA36B, 0xB565D8, 0xD9534F, 0x2AA5B8, 0x8A8F3C, 0x8B93A7].map {
        Color(red: Double($0 >> 16 & 255) / 255, green: Double($0 >> 8 & 255) / 255, blue: Double($0 & 255) / 255)
    }

    private struct Ask: Equatable { var window: String; var app: String?; var slot: Double?; var byCost: Bool }
    private var ask: Ask { Ask(window: window, app: app, slot: slot?.start, byCost: byCost) }

    var body: some View {
        ScrollView {
            LazyVStack(spacing: 12) {
                Picker("Window", selection: $window) {
                    ForEach(apiWindows, id: \.0) { Text($0.1).tag($0.0) }
                }.pickerStyle(.segmented)
                if let log {
                    if let error { Text(error).font(.caption).foregroundStyle(PM.amber) }
                    when(log)
                    shares(log)
                    list(log)
                } else { Placeholder(error: error) { await load() } }
            }
            .padding(.horizontal, 16).padding(.vertical, 12).frame(maxWidth: 720).frame(maxWidth: .infinity)
        }
        .background(PM.bg).navigationTitle("Call log").navigationBarTitleDisplayMode(.inline)
        .onChange(of: window) { slot = nil; app = nil; open = [] }
        .task(id: ask) { await load() }
        .refreshable { await load() }
    }

    // ---- when

    private func when(_ l: AILog) -> some View {
        let peak = max(l.slots.map(\.cost).max() ?? 0, 0.000001)
        return Card(title: "When it was spent", trailing: apiWindows.first { $0.0 == l.window }?.2) {
            HStack(alignment: .firstTextBaseline) {
                Text(Fmt.spend(slot?.cost ?? l.total.cost)).font(.system(size: 30, weight: .bold, design: .rounded))
                    .foregroundStyle(PM.text).monospacedDigit()
                Text("\(Fmt.count(slot?.calls ?? l.total.calls)) call\((slot?.calls ?? l.total.calls) == 1 ? "" : "s")").font(.subheadline).foregroundStyle(PM.muted)
            }
            Text(slot.map { name($0, l.hourly) } ?? (l.hourly ? "Tap an hour to see its calls." : "Tap a day to see its calls."))
                .font(.caption).foregroundStyle(slot == nil ? PM.faint : PM.accent)
            HStack(alignment: .bottom, spacing: 2) {
                ForEach(l.slots) { s in
                    Button { withAnimation(.snappy) { slot = slot?.start == s.start ? nil : s; open = [] } } label: {
                        VStack(spacing: 0) {
                            Spacer(minLength: 0)
                            ForEach(s.apps.sorted { $0.value < $1.value }, id: \.key) { p, c in
                                color(p, l).frame(height: 96 * c / peak)
                            }
                        }
                        .frame(maxWidth: .infinity).frame(height: 96)
                        .background(slot?.start == s.start ? PM.accent.opacity(0.25) : PM.card2.opacity(0.35))
                        .clipShape(RoundedRectangle(cornerRadius: 3))
                        .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel("\(name(s, l.hourly)): \(Fmt.spend(s.cost)), \(s.calls) calls")
                }
            }
            HStack {
                Text(l.slots.first.map { short($0, l.hourly) } ?? "")
                Spacer()
                Text(l.slots.last.map { short($0, l.hourly) } ?? "")
            }.font(.caption2).foregroundStyle(PM.faint)
        }
    }

    // ---- the whole

    private func shares(_ l: AILog) -> some View {
        Card(title: "Share of the total") {
            GeometryReader { geo in
                HStack(spacing: 0) {
                    ForEach(l.by_app) { a in color(a.project_id, l).frame(width: geo.size.width * (a.share ?? 0) / 100) }
                    Spacer(minLength: 0)
                }.background(PM.card2).clipShape(Capsule())
            }.frame(height: 10).accessibilityHidden(true)
            ForEach(l.by_app) { a in
                Button { withAnimation(.snappy) { app = app == a.project_id ? nil : a.project_id; open = [] } } label: {
                    HStack(spacing: 8) {
                        Circle().fill(color(a.project_id, l)).frame(width: 9, height: 9)
                        Text(a.app).font(.subheadline.weight(app == a.project_id ? .bold : .regular)).foregroundStyle(PM.text)
                        Text("\(Fmt.count(a.calls)) call\(a.calls == 1 ? "" : "s")").font(.caption).foregroundStyle(PM.faint)
                        Spacer()
                        Text(Fmt.spend(a.cost)).font(.caption).foregroundStyle(PM.muted).monospacedDigit()
                        Text(Fmt.share(a.share)).font(.subheadline.weight(.semibold)).foregroundStyle(PM.text).monospacedDigit()
                            .frame(minWidth: 52, alignment: .trailing)
                        Image(systemName: app == a.project_id ? "checkmark.circle.fill" : "circle").font(.caption)
                            .foregroundStyle(app == a.project_id ? PM.accent : PM.faint)
                    }.contentShape(Rectangle())
                }
                .buttonStyle(.plain).accessibilityAddTraits(app == a.project_id ? .isSelected : [])
                .accessibilityHint("Shows only this app's calls")
            }
        }
    }

    // ---- the calls

    @ViewBuilder private func list(_ l: AILog) -> some View {
        HStack {
            VStack(alignment: .leading, spacing: 2) {
                Text("\(l.matched.calls.formatted()) call\(l.matched.calls == 1 ? "" : "s")").font(.headline).foregroundStyle(PM.text)
                if app != nil || slot != nil {
                    Text("\(Fmt.spend(l.matched.cost)), \(Fmt.share(l.matched.share)) of the total").font(.caption).foregroundStyle(PM.muted)
                }
            }
            Spacer()
            if app != nil || slot != nil { Button("Show all") { app = nil; slot = nil; open = [] }.font(.caption.weight(.semibold)) }
            Menu {
                Picker("Order", selection: $byCost) { Text("Newest").tag(false); Text("Most expensive").tag(true) }
            } label: { Label(byCost ? "Most expensive" : "Newest", systemImage: "arrow.up.arrow.down").font(.caption.weight(.semibold)) }
        }.padding(.top, 6)
        ForEach(l.calls) { c in row(c, l) }
        if l.calls.isEmpty { Text("No calls here.").foregroundStyle(PM.muted).padding(.top, 20) }
        if l.more {
            Button(loadingMore ? "Loading…" : "Show more") { Task { await more() } }.buttonStyle(.bordered).disabled(loadingMore)
        }
        Text("Counts your apps and the Python scripts run on this Mac. Scripts run by hand are counted from December 26.")
            .font(.caption).foregroundStyle(PM.faint).frame(maxWidth: .infinity, alignment: .leading)
    }

    private func row(_ c: AILog.Call, _ l: AILog) -> some View {
        let shown = open.contains(c.id)
        return Button { withAnimation(.snappy) { if shown { open.remove(c.id) } else { open.insert(c.id) } } } label: {
            VStack(alignment: .leading, spacing: 8) {
                HStack(alignment: .top, spacing: 10) {
                    VStack(alignment: .leading, spacing: 3) {
                        Text(c.use.isEmpty ? "Unlabeled" : c.use).font(.subheadline.weight(.semibold)).foregroundStyle(PM.text)
                        HStack(spacing: 5) {
                            Circle().fill(color(c.project_id, l)).frame(width: 7, height: 7)
                            Text(([c.app, c.where].filter { !$0.isEmpty }).joined(separator: " · ")).lineLimit(shown ? nil : 1)
                        }.font(.caption).foregroundStyle(PM.muted)
                        if c.by_hand { Text("Run by hand").font(.caption2.weight(.semibold)).foregroundStyle(PM.amber) }
                        Text("\(at(c)) · \(c.model ?? "unknown model")").font(.caption2).foregroundStyle(PM.faint)
                    }
                    Spacer(minLength: 4)
                    VStack(alignment: .trailing, spacing: 3) {
                        Text(c.cost.map { Fmt.spend($0) } ?? (c.status == "ok" ? "No price" : c.status.capitalized))
                            .font(.subheadline.weight(.semibold)).monospacedDigit()
                            .foregroundStyle(c.status == "error" ? PM.red : c.status == "blocked" ? PM.amber : PM.text)
                        if c.cost != nil { Text("\(Fmt.share(c.share)) of total").font(.caption2).foregroundStyle(PM.faint).monospacedDigit() }
                    }
                }
                if shown {
                    if let w = c.what { Text(w).font(.caption).foregroundStyle(PM.text) }
                    HStack(alignment: .top) {
                        Stat(value: Fmt.tokens(c.tokens_in), label: c.cached > 0 ? "In, \(Fmt.tokens(c.cached)) cached" : "Tokens in")
                        Stat(value: Fmt.tokens(c.tokens_out), label: "Tokens out")
                        Stat(value: Fmt.ms(c.ms), label: "Took")
                    }
                    if let a = c.asked { Text("The app asked for \(a)").font(.caption).foregroundStyle(PM.muted) }
                    if c.web_searches > 0 { Text("\(c.web_searches) web search\(c.web_searches == 1 ? "" : "es")").font(.caption).foregroundStyle(PM.muted) }
                    if let k = c.key { Text("Key \(k)").font(.caption2.monospaced()).foregroundStyle(PM.faint) }
                }
            }
            .padding(12).frame(maxWidth: .infinity, alignment: .leading)
            .background(PM.card, in: RoundedRectangle(cornerRadius: 14, style: .continuous)).contentShape(Rectangle())
        }.buttonStyle(.plain)
    }

    // ---- words and loading

    private func color(_ project: String, _ l: AILog) -> Color {
        Self.colors[min(l.by_app.firstIndex { $0.project_id == project } ?? 7, 7)]
    }
    private func at(_ c: AILog.Call) -> String {
        guard let d = Fmt.date(c.at) else { return c.at }
        return Calendar.current.isDateInToday(d) ? "Today \(Fmt.time(d))" : d.formatted(.dateTime.month(.abbreviated).day().hour().minute())
    }
    private func name(_ s: AILog.Slot, _ hourly: Bool) -> String {
        hourly ? "\(s.date.formatted(.dateTime.weekday(.abbreviated).hour())) to \(Date(timeIntervalSince1970: s.end).formatted(.dateTime.hour()))"
               : s.date.formatted(.dateTime.weekday(.wide).month(.abbreviated).day())
    }
    private func short(_ s: AILog.Slot, _ hourly: Bool) -> String {
        s.date.formatted(hourly ? .dateTime.hour() : .dateTime.month(.abbreviated).day())
    }

    private func path(_ extra: [URLQueryItem] = []) -> String {
        var q = URLComponents()
        q.queryItems = [.init(name: "window", value: window), .init(name: "sort", value: byCost ? "cost" : "recent")] + extra
        if let app { q.queryItems?.append(.init(name: "project_id", value: app)) }
        if let slot { q.queryItems? += [.init(name: "start", value: "\(slot.start)"), .init(name: "end", value: "\(slot.end)")] }
        return "/api/ai/log?" + (q.percentEncodedQuery ?? "")
    }

    private func load() async {
        let asked = ask
        do {
            let fresh: AILog = try await API.get(path())
            if asked == ask { log = fresh; error = nil }
        } catch {
            if !Task.isCancelled, asked == ask { self.error = (error as? APIError)?.message ?? "Couldn't load the calls." }
        }
    }

    private func more() async {
        guard let l = log else { return }
        let asked = ask
        loadingMore = true
        defer { loadingMore = false }
        do {
            let next: AILog = try await API.get(path([.init(name: "offset", value: "\(l.calls.count)"), .init(name: "asof", value: "\(l.asof)")]))
            guard asked == ask, log?.asof == l.asof else { return }
            log?.calls += next.calls
            log?.more = next.more
            error = nil
        } catch { self.error = (error as? APIError)?.message ?? "Couldn't load more calls." }
    }
}
