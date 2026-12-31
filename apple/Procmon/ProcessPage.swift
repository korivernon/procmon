// One process up close, opened from its row on Projects: how it's doing now, then its log, history, growth and setup
// to drill into, and its buttons (Controls.swift). (Asked 12/28: "click into this and it pop out the page for this
// particular process where I can see and drill into different details".)
import Charts
import SwiftUI

/// A page that pops up over Projects, with its own Back and Done.
struct PopUp<Content: View>: View {
    @Environment(\.dismiss) private var dismiss
    @ViewBuilder var content: Content
    var body: some View {
        NavigationStack {
            content.toolbar { ToolbarItem(placement: .confirmationAction) { Button("Done") { dismiss() } } }
        }
        .preferredColorScheme(.dark)
    }
}

struct ProcessPage: View {
    var id: String
    var name: String
    @State private var d: ProcessDetail?
    @State private var error: String?

    var body: some View {
            ScrollView {
                VStack(spacing: 14) {
                    if let d {
                        if let error { Text(error).font(.caption).foregroundStyle(PM.amber) }
                        top(d)
                        ControlBar(p: d.proc) { await load() }
                        if let r = d.running { now(r) }
                        drill(d)
                        GrowthCard(growth: d.growth, hasDB: !d.db_tables.isEmpty)
                        setup(d)
                    } else {
                        Placeholder(error: error) { await load() }
                    }
                }
                .padding(.horizontal, 16).padding(.vertical, 12)
                .frame(maxWidth: 720).frame(maxWidth: .infinity)
            }
            .background(PM.bg)
            .navigationTitle(name).navigationBarTitleDisplayMode(.inline)
            .refreshable { await load() }
            .task {
                while !Task.isCancelled {
                    await load()
                    try? await Task.sleep(for: .seconds(10))
                }
            }
    }

    private func load() async {
        do { d = try await API.get("/api/app/process/\(id)"); error = nil }
        catch is CancellationError {}
        catch let e as URLError where e.code == .cancelled {}
        catch { self.error = (error as? APIError)?.message ?? "Can't reach procmon." }
    }

    // ---- how it's doing

    private func top(_ d: ProcessDetail) -> some View {
        let color = d.elsewhere && d.running == nil ? PM.faint : PM.status(d.status)
        return Card {
            HStack(spacing: 10) {
                Circle().fill(color).frame(width: 12, height: 12).shadow(color: color.opacity(0.6), radius: 5)
                Text(state(d)).font(.system(.title2, design: .rounded).weight(.bold)).foregroundStyle(PM.text)
            }
            VStack(alignment: .leading, spacing: 4) {
                ForEach(lines(d), id: \.self) { Text($0).font(.subheadline).foregroundStyle(PM.muted) }
            }
            if d.awaiting_restart_confirmation {
                Text("It crashed and is waiting for your OK to start again.").font(.subheadline).foregroundStyle(PM.amber)
            } else if d.gave_up {
                Text("procmon stopped restarting it after repeated crashes. Start it again below.")
                    .font(.subheadline).foregroundStyle(PM.amber)
            }
        }
    }

    private func state(_ d: ProcessDetail) -> String {
        if d.running != nil { return "Running" }
        if d.elsewhere { return (d.runs_on ?? "").isEmpty ? "Not on this computer" : "Runs on \(d.runs_on!)" }
        if d.run_mode == "scheduled" { return d.status == "green" ? "Waiting for its next run" : "Needs a look" }
        return d.desired_state == "stopped" ? "Stopped" : "Down"
    }

    private func lines(_ d: ProcessDetail) -> [String] {
        var out = [d.project + (d.machine.map { " · \($0)" } ?? "")]
        func ago(_ s: String?) -> String? {
            Fmt.date(s).map { "\($0.formatted(date: .abbreviated, time: .shortened)) (\($0.formatted(.relative(presentation: .named))))" }
        }
        if d.running == nil, let why = d.off_here, !why.isEmpty, (d.runs_on ?? "").isEmpty { out.append(why) }
        if let t = ago(d.last_started_at) { out.append((d.run_mode == "scheduled" ? "Last ran " : "Started ") + t) }
        if d.running == nil, d.run_mode != "scheduled", let t = ago(d.last_stopped_at) { out.append("Stopped " + t) }
        if let t = ago(d.next_run) { out.append("Next run " + t) }
        if d.running == nil, let c = d.last_exit_code { out.append(c == 0 ? "The last run finished without errors" : "The last run ended with exit code \(c)") }
        return out
    }

    private func now(_ r: ProcessDetail.Running) -> some View {
        Card(title: "Right now", trailing: "every 10 seconds") {
            HStack {
                Stat(value: String(format: "%.1f%%", r.cpu), label: "of one CPU core")
                Stat(value: Fmt.bytes(r.memory), label: "Memory")
                Stat(value: r.ports.isEmpty ? "None" : r.ports.map(String.init).joined(separator: ", "), label: r.ports.count == 1 ? "Port" : "Ports")
            }
            if r.parts.count > 1 {
                NavigationLink { PartsPage(r: r) } label: { DrillRow(icon: "square.stack.3d.down.right", title: "Programs", value: "\(r.parts.count)") }
                    .buttonStyle(.plain)
            }
        }
    }

    // ---- drill in

    private func drill(_ d: ProcessDetail) -> some View {
        Card {
            NavigationLink { LogPage(id: d.id, name: d.name) } label: { DrillRow(icon: "text.alignleft", title: "Log", value: "Latest lines") }
                .buttonStyle(.plain)
            Divider().overlay(PM.card2)
            NavigationLink { HistoryPage(id: d.id, only: "crashes") } label: {
                DrillRow(icon: "exclamationmark.triangle", title: "Crashes", value: crashes(d), tint: (d.crashes["24h"] ?? 0) > 0 ? PM.amber : PM.muted)
            }.buttonStyle(.plain)
            Divider().overlay(PM.card2)
            NavigationLink { HistoryPage(id: d.id, only: "all") } label: {
                DrillRow(icon: "clock.arrow.circlepath", title: "History", value: d.events.first.flatMap { Fmt.date($0.at) }.map { $0.formatted(.relative(presentation: .named)) } ?? "Nothing yet")
            }.buttonStyle(.plain)
            if let url = d.public_url, let u = URL(string: url) {
                Divider().overlay(PM.card2)
                Link(destination: u) { DrillRow(icon: "safari", title: "Open its site", value: u.host() ?? "") }.buttonStyle(.plain)
            }
        }
    }

    private func crashes(_ d: ProcessDetail) -> String {
        let day = d.crashes["24h"] ?? 0, month = d.crashes["30d"] ?? 0
        return month == 0 ? "None in 30 days" : "\(day) today · \(month) in 30 days"
    }

    // ---- how it's set up

    private func setup(_ d: ProcessDetail) -> some View {
        Card(title: "Setup") {
            fact("Command", d.command, mono: true)
            if let w = d.working_dir, !w.isEmpty { fact("Folder", w, mono: true) }
            if let c = d.schedule_cron, d.run_mode == "scheduled" { fact("Schedule", c, mono: true) }
            if let pid = d.pid { fact("Process ID", String(pid), mono: true) }
            if d.run_mode != "scheduled" { fact("Starts with procmon", d.autostart ? "Yes" : "No") }
            if d.live_only { fact("Runs on", "Only the live computer") }
            if !d.db_tables.isEmpty { fact("Database tables", d.db_tables.joined(separator: "\n"), mono: true) }
            if !d.env_names.isEmpty { fact("Settings it's given (names only)", d.env_names.joined(separator: "\n"), mono: true) }
        }
    }

    private func fact(_ label: String, _ value: String, mono: Bool = false) -> some View {
        VStack(alignment: .leading, spacing: 3) {
            Text(label).font(.caption).foregroundStyle(PM.muted)
            Text(value).font(mono ? .footnote.monospaced() : .subheadline).foregroundStyle(PM.text).textSelection(.enabled)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }
}

/// One line that opens something.
struct DrillRow: View {
    var icon: String
    var title: String
    var value: String
    var tint: Color = PM.muted
    var body: some View {
        HStack(spacing: 12) {
            Image(systemName: icon).foregroundStyle(PM.accent).frame(width: 22)
            Text(title).font(.subheadline.weight(.medium)).foregroundStyle(PM.text)
            Spacer()
            Text(value).font(.caption).foregroundStyle(tint).lineLimit(1)
            Image(systemName: "chevron.right").font(.caption2.weight(.bold)).foregroundStyle(PM.faint)
        }
        .frame(minHeight: 28).contentShape(Rectangle())
    }
}

/// What it wrote to its log and its database tables; touch a bar for that stretch.
struct GrowthCard: View {
    var growth: [String: [ProcessDetail.Slot]]
    var hasDB: Bool
    @State private var span = "24h"
    @State private var picked: Int?

    var body: some View {
        let slots = growth[span] ?? []
        let one = picked.flatMap { slots.indices.contains($0) ? slots[$0] : nil }
        let log = one?.log ?? slots.reduce(0) { $0 + $1.log }, db = one?.db ?? slots.reduce(0) { $0 + $1.db }
        Card(title: "Data written", trailing: one.flatMap { Fmt.date($0.start) }.map { "from " + $0.formatted(date: .abbreviated, time: .shortened) }) {
            Picker("Period", selection: $span) { Text("24 hours").tag("24h"); Text("7 days").tag("7d"); Text("30 days").tag("30d") }
                .pickerStyle(.segmented)
            HStack {
                Stat(value: Fmt.bytes(log), label: "Log", tint: PM.accent)
                if hasDB { Stat(value: Fmt.bytes(db), label: "Database", tint: PM.apps) }
            }
            Chart {
                ForEach(Array(slots.enumerated()), id: \.offset) { i, s in
                    BarMark(x: .value("When", i), y: .value("Log", s.log)).foregroundStyle(PM.accent.opacity(picked == nil || picked == i ? 1 : 0.35))
                    if hasDB {
                        BarMark(x: .value("When", i), y: .value("Database", s.db)).foregroundStyle(PM.apps.opacity(picked == nil || picked == i ? 1 : 0.35))
                    }
                }
            }
            .chartXSelection(value: $picked)
            .chartXScale(domain: -0.6...(Double(max(slots.count, 1)) - 0.4))
            .chartXAxis(.hidden)
            .chartYAxis {
                AxisMarks(position: .trailing, values: .automatic(desiredCount: 3)) { v in
                    AxisGridLine().foregroundStyle(PM.card2)
                    AxisValueLabel { if let b = v.as(Double.self) { Text(Fmt.bytes(b)).font(.caption2) } }
                }
            }
            .frame(height: 110)
            HStack {
                Text(["24h": "24 hours ago", "7d": "7 days ago", "30d": "30 days ago"][span] ?? "")
                Spacer()
                Text("Now")
            }.font(.caption2).foregroundStyle(PM.faint)
        }
        .onChange(of: span) { picked = nil }
    }
}

/// The process and everything it started.
struct PartsPage: View {
    var r: ProcessDetail.Running
    var body: some View {
        ScrollView {
            Card(title: "Programs", trailing: "\(r.threads) threads") {
                ForEach(r.parts) { p in
                    HStack {
                        VStack(alignment: .leading, spacing: 2) {
                            Text(p.name).font(.subheadline.weight(.medium)).foregroundStyle(PM.text)
                            Text(verbatim: "Process \(p.pid) · \(p.threads) threads").font(.caption).foregroundStyle(PM.muted)
                        }
                        Spacer()
                        VStack(alignment: .trailing, spacing: 2) {
                            Text(Fmt.bytes(p.memory)).font(.subheadline).foregroundStyle(PM.text).monospacedDigit()
                            Text(String(format: "%.1f%% CPU", p.cpu)).font(.caption).foregroundStyle(PM.muted).monospacedDigit()
                        }
                    }
                }
            }
            .padding(16)
        }
        .background(PM.bg).navigationTitle("Programs").navigationBarTitleDisplayMode(.inline)
    }
}

/// The end of its log, kept current; search it, or load further back.
struct LogPage: View {
    var id: String
    var name: String
    var machine: String?          // on a linked computer; procmon asks it for the lines
    @State private var text: String?
    @State private var error: String?
    @State private var count = 300
    @State private var search = ""
    @State private var follow = true

    private struct Line: Identifiable { var id: Int; var text: String }
    private var lines: [Line] {
        (text ?? "").split(separator: "\n", omittingEmptySubsequences: false).enumerated()
            .filter { search.isEmpty || $0.element.localizedCaseInsensitiveContains(search) }
            .map { Line(id: $0.offset, text: String($0.element)) }
    }

    var body: some View {
        let shown = lines
        ScrollView {
            if text == nil {
                Placeholder(error: error) { await load() }.padding(16)
            } else {
                LazyVStack(alignment: .leading, spacing: 3) {
                    if let error { Text(error).font(.caption).foregroundStyle(PM.amber) }
                    if count < 3000 {
                        Button("Load further back") { follow = false; count = min(count * 3, 3000); Task { await load() } }
                            .font(.caption.weight(.semibold)).tint(PM.accent).padding(.vertical, 8)
                    }
                    ForEach(shown) { l in
                        Text(l.text.isEmpty ? " " : l.text).font(.caption2.monospaced()).foregroundStyle(color(l.text))
                            .textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading)
                    }
                    if shown.isEmpty || text == "" {
                        Text(search.isEmpty ? "Nothing in the log yet." : "No lines have that.").foregroundStyle(PM.muted).padding(.top, 30)
                    }
                }
                .padding(.horizontal, 12).padding(.vertical, 8)
            }
        }
        .defaultScrollAnchor(.bottom)
        .background(PM.sunken)
        .searchable(text: $search, prompt: "Find in the log")
        .navigationTitle("Log").navigationBarTitleDisplayMode(.inline)
        .toolbar {
            ToolbarItem(placement: .topBarTrailing) {
                Button { follow.toggle() } label: { Image(systemName: follow ? "pause.fill" : "play.fill") }
                    .accessibilityLabel(follow ? "Pause updates" : "Keep it updating")
            }
            ToolbarItem(placement: .topBarTrailing) {
                Button { UIPasteboard.general.string = shown.map(\.text).joined(separator: "\n") } label: { Image(systemName: "doc.on.doc") }
                    .accessibilityLabel("Copy the log").disabled(shown.isEmpty)
            }
        }
        .task(id: follow) {
            if text == nil { await load() }
            while follow, !Task.isCancelled {
                try? await Task.sleep(for: .seconds(5))
                if !Task.isCancelled { await load() }
            }
        }
    }

    private var path: String {
        machine.map { "/nodes/" + ($0.addingPercentEncoding(withAllowedCharacters: .alphanumerics) ?? $0) } ?? ""
    }

    private func color(_ s: String) -> Color {
        if s.contains("ERROR") || s.contains("CRITICAL") || s.contains("Traceback") || s.contains("Exception") { return PM.red }
        return s.contains("WARN") ? PM.amber : PM.text.opacity(0.85)
    }

    private func load() async {
        do {
            let l: ProcessLog = try await API.get(path + "/processes/\(id)/logs?lines=\(count)", timeout: machine == nil ? 20 : 45)
            if l.log != text { text = l.log }
            error = nil
        } catch is CancellationError {
        } catch let e as URLError where e.code == .cancelled {
        } catch { self.error = (error as? APIError)?.message ?? "Can't reach procmon." }
    }
}

/// Starts, stops and crashes, newest first.
struct HistoryPage: View {
    var id: String
    @State var only: String
    @State private var events: [ProcessDetail.Event]?
    @State private var more = false
    @State private var error: String?

    var body: some View {
        ScrollView {
            LazyVStack(spacing: 12) {
                Picker("Show", selection: $only) { Text("Everything").tag("all"); Text("Crashes").tag("crashes") }.pickerStyle(.segmented)
                if let events {
                    if events.isEmpty {
                        Text(only == "crashes" ? "It hasn't crashed." : "Nothing yet.").foregroundStyle(PM.muted).padding(.top, 30)
                    } else {
                        Card {
                            ForEach(events) { row($0) }
                            if more {
                                Button("Show older") { Task { await load(from: events.count) } }
                                    .font(.subheadline.weight(.semibold)).tint(PM.accent)
                            }
                        }
                    }
                    if let error { Text(error).font(.caption).foregroundStyle(PM.amber) }
                } else { Placeholder(error: error) { await load(from: 0) } }
            }
            .padding(16).frame(maxWidth: 720).frame(maxWidth: .infinity)
        }
        .background(PM.bg).navigationTitle("History").navigationBarTitleDisplayMode(.inline)
        .task(id: only) { events = nil; await load(from: 0) }
        .refreshable { await load(from: 0) }
    }

    private func row(_ e: ProcessDetail.Event) -> some View { EventRow(e: e) }

    private func load(from offset: Int) async {
        do {
            let r: ProcessEvents = try await API.get("/api/app/process/\(id)/events?only=\(only)&offset=\(offset)")
            let have = Set((offset == 0 ? [] : events ?? []).map(\.id))
            events = (offset == 0 ? [] : events ?? []) + r.events.filter { !have.contains($0.id) }
            more = r.more
            error = nil
        } catch is CancellationError {
        } catch let e as URLError where e.code == .cancelled {
        } catch { self.error = (error as? APIError)?.message ?? "Can't reach procmon." }
    }
}

/// One start, stop or crash; on a project's page it says which process.
struct EventRow: View {
    var e: ProcessDetail.Event
    var body: some View {
        let (label, color): (String, Color) = switch e.type {
        case "started": ("Started", PM.green)
        case "stopped": ("Stopped", PM.faint)
        case "crashed": ("Crashed", PM.red)
        case "restart_failed": ("Couldn't start", PM.red)
        default: (e.type.replacingOccurrences(of: "_", with: " ").capitalized, PM.amber)
        }
        return HStack(alignment: .top, spacing: 10) {
            Circle().fill(color).frame(width: 7, height: 7).padding(.top, 6)
            VStack(alignment: .leading, spacing: 2) {
                HStack {
                    Text((e.process.map { "\($0) · " } ?? "") + label.lowercasedIf(e.process != nil)).font(.subheadline.weight(.medium)).foregroundStyle(PM.text)
                    Spacer()
                    if let t = Fmt.date(e.at) { Text(t.formatted(date: .abbreviated, time: .shortened)).font(.caption).foregroundStyle(PM.muted) }
                }
                if !e.detail.isEmpty { Text(e.detail).font(.caption).foregroundStyle(PM.muted).textSelection(.enabled) }
            }
        }
    }
}

private extension String {
    func lowercasedIf(_ yes: Bool) -> String { yes ? lowercased() : self }
}

/// A project up close: its processes together, each opening its own page.
struct ProjectPage: View {
    var id: String
    var name: String
    @State private var d: ProjectDetail?
    @State private var error: String?

    var body: some View {
        ScrollView {
            VStack(spacing: 14) {
                if let d {
                    if let error { Text(error).font(.caption).foregroundStyle(PM.amber) }
                    Card(title: "Right now", trailing: d.machine) {
                        HStack {
                            Stat(value: "\(d.running) of \(d.processes.count)", label: "Running")
                            Stat(value: Fmt.bytes(d.memory), label: "Memory")
                            Stat(value: String(format: "%.1f%%", d.cpu), label: "of one CPU core")
                        }
                        if let url = d.public_url, let u = URL(string: url) {
                            Divider().overlay(PM.card2)
                            Link(destination: u) { DrillRow(icon: "safari", title: "Open its site", value: u.host() ?? "") }.buttonStyle(.plain)
                        }
                    }
                    Card(title: "Processes") {
                        ForEach(d.processes) { p in
                            HStack(spacing: 4) {
                                NavigationLink { ProcessPage(id: p.id, name: p.name) } label: { ProcessRow(proc: p) }.buttonStyle(.plain)
                                ControlMenu(p: p) { await load() }
                            }
                        }
                        if d.processes.isEmpty { Text("It has no processes.").font(.subheadline).foregroundStyle(PM.muted) }
                    }
                    MoveCards(project: name)
                    Card(title: "Last 30 days") {
                        HStack {
                            Stat(value: "\(d.crashes["30d"] ?? 0)", label: "Crashes", tint: (d.crashes["24h"] ?? 0) > 0 ? PM.amber : PM.text)
                            Stat(value: Fmt.count(d.ai_calls), label: "AI calls")
                            Stat(value: Fmt.spend(d.ai_cost), label: "AI cost", tint: PM.apps)
                        }
                    }
                    GrowthCard(growth: d.growth, hasDB: d.has_db)
                    if !d.events.isEmpty { Card(title: "Latest history") { ForEach(d.events) { EventRow(e: $0) } } }
                } else {
                    Placeholder(error: error) { await load() }
                }
            }
            .padding(.horizontal, 16).padding(.vertical, 12)
            .frame(maxWidth: 720).frame(maxWidth: .infinity)
        }
        .background(PM.bg)
        .navigationTitle(name).navigationBarTitleDisplayMode(.inline)
        .refreshable { await load() }
        .task {
            while !Task.isCancelled {
                await load()
                try? await Task.sleep(for: .seconds(10))
            }
        }
    }

    private func load() async {
        do { d = try await API.get("/api/app/project/\(id)"); error = nil }
        catch is CancellationError {}
        catch let e as URLError where e.code == .cancelled {}
        catch { self.error = (error as? APIError)?.message ?? "Can't reach procmon." }
    }
}
