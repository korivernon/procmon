// Projects, Usage and Cloudflare -- procmon's dashboard, usage page and Cloudflare page, read-only. (Starting and
// stopping processes stays on the web page, behind its confirmations.)
import SwiftUI

struct ProjectsView: View {
    @State private var projects: [ProjectStatus]?
    @State private var machines: [Machine] = []
    @State private var computers: [Computer] = []
    @State private var error: String?
    @State private var machinesError: String?
    @State private var filter = "All"
    @AppStorage(FoldedComputers.key) private var folded = ""
    @State private var machine = "All"          // "All", Self.hub, or a linked computer's name
    /// the computer the app talks to; the others report to it
    static let hub = "MacBook Pro"

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(spacing: 12) {
                    ScreenHeader(title: "Projects", sub: projects.map { summary(here($0) + machines.flatMap(\.current)) })
                    Picker("Show", selection: $filter) {
                        Text("All").tag("All"); Text("Problems").tag("Problems"); Text("Running").tag("Running")
                    }.pickerStyle(.segmented)
                    if let projects {
                        if !machines.isEmpty { machinePicker }
                        if machine == "All" {
                            if !computers.isEmpty { ComputersCard(list: computers) { n in withAnimation(.snappy) { machine = n } } }
                        } else if let c = computers.first(where: { $0.name == machine || ($0.hub && machine == Self.hub) }) {
                            ComputerCard(c: c)
                        }
                        if let machinesError { Text(machinesError).font(.caption).foregroundStyle(PM.amber) }
                        let mine = machine == "All" || machine == Self.hub ? shown(here(projects)) : []
                        let others = machines.filter { machine == "All" || machine == $0.name }
                        if !mine.isEmpty {
                            ProjectList(on: Self.hub, all: here(projects), projects: mine)
                        }
                        ForEach(others) { m in
                            let list = shown(m.current)
                            if !list.isEmpty || filter == "All" || machine == m.name {
                                ProjectList(on: m.name, all: m.current, projects: list, machine: m.name,
                                            offline: m.ok ? nil : m.error ?? "isn't answering")
                            }
                        }
                        if mine.isEmpty && others.allSatisfy({ shown($0.current).isEmpty }) && filter != "All" {
                            Text(filter == "Problems" ? "Nothing's wrong." : "Nothing here.").foregroundStyle(PM.muted)
                                .padding(.top, 30)
                        }
                    } else {
                        Placeholder(error: error) { await load() }
                    }
                }
                .padding(.horizontal, 16).padding(.bottom, 24)
                .frame(maxWidth: 720).frame(maxWidth: .infinity)
            }
            .background(PM.bg)
            .refreshable { await load() }
            .task {
                while !Task.isCancelled {
                    await load()
                    try? await Task.sleep(for: .seconds(20))
                }
            }
        }
    }

    private func summary(_ ps: [ProjectStatus]) -> String {
        let procs = ps.flatMap(\.processes)
        let bad = procs.filter { $0.isDown }.count
        return "\(ps.count) projects · \(procs.count) processes" + (bad > 0 ? " · \(bad) down" : "")
    }

    /// This computer's list without the projects that really run on another one listed below.
    private func here(_ ps: [ProjectStatus]) -> [ProjectStatus] {
        let there = Set(machines.flatMap { $0.projects ?? [] }.map(\.name))
        return ps.filter { p in p.processes.isEmpty || !p.processes.allSatisfy(\.elsewhere) || !there.contains(p.name) }
    }

    /// One computer at a time, or all of them; a gray dot is one that's off.
    private var machinePicker: some View {
        ScrollView(.horizontal, showsIndicators: false) {
            HStack(spacing: 8) {
                chip("All", dot: nil)
                chip(Self.hub, dot: PM.green)
                ForEach(machines) { m in chip(m.name, dot: m.ok ? PM.green : PM.faint) }
            }
        }
    }

    private func chip(_ name: String, dot: Color?) -> some View {
        let on = machine == name
        return Button {
            withAnimation(.snappy) {
                if on, name != "All" { FoldedComputers.toggle(name, in: &folded) } else { machine = name }
            }
        } label: {
            HStack(spacing: 6) {
                if let dot { Circle().fill(dot).frame(width: 7, height: 7) }
                Text(name).font(.subheadline.weight(.medium))
            }
            .padding(.horizontal, 14).frame(minHeight: 44)
            .foregroundStyle(on ? PM.text : PM.muted)
            .background(on ? PM.accent.opacity(0.28) : PM.card, in: Capsule())
            .contentShape(Capsule())
        }
        .buttonStyle(.plain)
        .accessibilityLabel(name + (dot == PM.faint ? ", offline" : "")).accessibilityAddTraits(on ? .isSelected : [])
    }

    private func shown(_ ps: [ProjectStatus]) -> [ProjectStatus] {
        switch filter {
        case "Problems": return ps.filter { p in p.processes.contains { $0.isDown || ($0.status == "amber" && !$0.elsewhere) } }
        case "Running": return ps.filter { p in p.processes.contains { $0.desired_state == "running" } }
        default: return ps
        }
    }

    private func load() async {
        async let others: Void = loadMachines()     // asked for alongside, so a slow answer doesn't hold up the list
        async let status: Void = loadComputers()
        await loadHere()
        await others
        await status
    }

    private func loadComputers() async {
        // left as it was when it can't be had: the lists still say what's running and what's offline
        if let c: [Computer] = try? await API.get("/api/computers", timeout: 30) { computers = c }
    }

    private func loadMachines() async {
        do {
            do { machines = try await API.get("/api/nodes", timeout: 30) }
            catch {                                     // one that got lost on its way, such as when the phone just woke up
                try await Task.sleep(for: .seconds(2))
                machines = try await API.get("/api/nodes", timeout: 30)
            }
            machinesError = nil
            if machine != "All", machine != Self.hub, !machines.contains(where: { $0.name == machine }) { machine = "All" }
        } catch { if !Task.isCancelled, machines.isEmpty { machinesError = "Couldn't get the other computers. Pull down to try again." } }
    }

    private func loadHere() async {
        do { projects = try await API.get("/api/status", timeout: 30); error = nil }
        catch { self.error = (error as? APIError)?.message ?? "Can't reach procmon." }
    }
}

/// One computer's projects in one card, a row each, titled like the Cloudflare tab's tunnels; what needs a look comes
/// first. (Asked 12/29: "can you fix the UI here", when each project had a card of its own, then "separated similar to
/// this" with a picture of that tab.)
struct ProjectList: View {
    /// the computer's name
    var on: String
    /// everything there, for the count
    var all: [ProjectStatus]
    /// what the filter leaves
    var projects: [ProjectStatus]
    /// the linked computer they're on; nil for the one the app talks to
    var machine: String?
    var offline: String?
    var body: some View {
        let list = projects.filter(\.needsLook) + projects.filter { !$0.needsLook }
        VStack(alignment: .leading, spacing: 0) {
            HStack(alignment: .firstTextBaseline) {
                Text(on.uppercased()).font(.caption.weight(.semibold)).tracking(0.8).foregroundStyle(PM.muted)
                Spacer()
                Text(offline.map { "Offline · " + $0 } ?? running).font(.caption).foregroundStyle(PM.faint).multilineTextAlignment(.trailing)
            }
            .padding(.horizontal, 16).padding(.top, 14).padding(.bottom, 6)
            .accessibilityElement(children: .combine).accessibilityAddTraits(.isHeader)
            ForEach(list) { p in
                ProjectRow(p: p, machine: machine)
                if p.id != list.last?.id { Divider().overlay(PM.card2).padding(.leading, 37) }
            }
            if list.isEmpty {
                Text(offline != nil ? "Its projects show when it's back." : "procmon is running there, with no projects set up.")
                    .font(.subheadline).foregroundStyle(PM.muted).padding(.horizontal, 16).padding(.vertical, 6)
            }
        }
        .padding(.bottom, 6)
        .background(PM.card, in: RoundedRectangle(cornerRadius: 18, style: .continuous))
        .overlay(RoundedRectangle(cornerRadius: 18, style: .continuous).stroke(Color.white.opacity(0.05)))
    }
    private var running: String {
        let here = all.flatMap(\.processes).filter { !$0.elsewhere }
        return here.isEmpty ? "" : "\(here.filter { $0.status == "green" }.count) of \(here.count) running"
    }
}

extension ProjectStatus {
    var needsLook: Bool {
        !processes.allSatisfy(\.elsewhere) && (PM.status(status) == PM.amber || processes.contains(where: \.isDown))
    }
}

struct ProjectRow: View {
    var p: ProjectStatus
    var machine: String?
    /// What was tapped; until then a project that needs a look is open by itself (asked 12/26).
    @State private var tapped: Bool?
    @State private var shown: ProjectStatus.Proc?
    @State private var page = false
    private var open: Bool { tapped ?? p.needsLook }

    var body: some View {
        VStack(spacing: 0) {
            // the whole row slides it open; what's inside opens the pages (asked 12/29)
            Button { withAnimation(.snappy) { tapped = !open } } label: {
                HStack(spacing: 12) {
                    Circle().fill(dot).frame(width: 9, height: 9)
                    VStack(alignment: .leading, spacing: 1) {
                        Text(p.name).font(.body.weight(.medium)).foregroundStyle(PM.text)
                        Text(line).font(.caption).foregroundStyle(p.needsLook ? dot : PM.muted)
                    }
                    .multilineTextAlignment(.leading)
                    Spacer(minLength: 8)
                    Image(systemName: "chevron.down").font(.caption.weight(.bold)).foregroundStyle(PM.faint)
                        .rotationEffect(.degrees(open ? 180 : 0))
                }
                .padding(.horizontal, 16).padding(.vertical, 9).frame(minHeight: 52).contentShape(Rectangle())
            }
            .buttonStyle(.plain).accessibilityHint(open ? "Hides its processes" : "Shows its processes")
            if open {
                VStack(spacing: 0) {
                    // first, right under its name (asked 12/30)
                    Button { page = true } label: {
                        HStack {
                            Text("Open \(p.name)").font(.subheadline.weight(.medium)).foregroundStyle(PM.accent)
                            Spacer()
                            Image(systemName: "chevron.right").font(.caption2.weight(.bold)).foregroundStyle(PM.faint)
                        }
                        .frame(minHeight: 44).contentShape(Rectangle())
                    }
                    .buttonStyle(.plain).accessibilityHint("Opens the project")
                    Divider().overlay(PM.card2)
                    ForEach(p.processes) { proc in
                        HStack(spacing: 4) {
                            Button { shown = proc } label: { ProcessRow(proc: proc).padding(.vertical, 8) }
                                .buttonStyle(.plain).accessibilityHint("Opens this process")
                            ControlMenu(p: proc, machine: machine)
                        }
                    }
                }
                .padding(.horizontal, 14).padding(.vertical, 2)
                .background(PM.sunken, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
                .padding(.leading, 37).padding(.trailing, 14).padding(.bottom, 12)
                .transition(.opacity.combined(with: .move(edge: .top)))
            }
        }
        .clipped()
        .onChange(of: p.status) { tapped = nil }
        .sheet(item: $shown) { proc in
            PopUp {
                if let machine { MachineProcessPage(machine: machine, project: p, start: proc) }
                else { ProcessPage(id: proc.id, name: proc.name) }
            }
        }
        .sheet(isPresented: $page) {
            PopUp {
                if let machine { MachineProjectPage(machine: machine, p: p) }
                else { ProjectPage(id: p.id, name: p.name) }
            }
        }
    }

    private var dot: Color {
        p.processes.allSatisfy(\.elsewhere) ? PM.faint : p.processes.contains(where: \.isDown) ? PM.red : PM.status(p.status)
    }

    /// Always names the computer (asked 12/29: "they should state the computer that it is running on").
    private var line: String {
        let on = machine ?? ProjectsView.hub
        if p.processes.isEmpty { return "No processes yet" }
        let here = p.processes.filter { !$0.elsewhere }
        let other = p.processes.first { $0.elsewhere && !($0.runs_on ?? "").isEmpty }?.runs_on
        if here.isEmpty { return other.map { "Runs on \($0)" } ?? "Not on \(on)" }
        let away = p.processes.count - here.count
        let rest = away > 0 ? " · \(away) on \(other ?? "another computer")" : ""
        let down = here.filter(\.isDown).map(\.name)
        if !down.isEmpty { return (p.processes.count == 1 ? "Down" : down.joined(separator: ", ") + " down") + " on \(on)" + rest }
        if here.count == 1, let one = here.first {
            let what = one.run_mode == "scheduled" ? (one.status == "amber" ? "Last run failed" : "Scheduled")
                : one.desired_state == "stopped" ? "Stopped" : one.status == "green" ? "Running" : "Starting"
            return what + " on \(on)" + rest
        }
        return "\(here.filter { $0.status == "green" }.count) of \(here.count) running on \(on)" + rest
    }
}

struct ProcessRow: View {
    var proc: ProjectStatus.Proc
    var body: some View {
        HStack(alignment: .top, spacing: 10) {
            Circle().fill(proc.elsewhere ? PM.faint : PM.status(proc.status)).frame(width: 7, height: 7).padding(.top, 6)
            VStack(alignment: .leading, spacing: 2) {
                Text(proc.name).font(.subheadline.weight(.medium)).foregroundStyle(PM.text)
                Text(detail).font(.caption).foregroundStyle(PM.muted)
            }
            Spacer()
            if proc.awaiting_restart_confirmation == true {
                Text("Needs OK").font(.caption2.weight(.semibold)).padding(.horizontal, 7).padding(.vertical, 3)
                    .background(PM.amber.opacity(0.2), in: Capsule()).foregroundStyle(PM.amber)
            }
            Image(systemName: "chevron.right").font(.caption2.weight(.bold)).foregroundStyle(PM.faint).padding(.top, 5)
        }
        .contentShape(Rectangle())
    }

    private var detail: String {
        if proc.elsewhere { return proc.place }
        var bits: [String] = []
        if proc.run_mode == "scheduled", let c = proc.schedule_cron { bits.append("Scheduled · \(c)") }
        else if proc.desired_state == "stopped" { bits.append("Stopped") }
        else { bits.append(proc.status == "green" ? "Running" : proc.status == "red" ? "Down" : "Starting") }
        if let d = Fmt.date(proc.status == "green" ? proc.last_started_at : proc.last_stopped_at) {
            bits.append((proc.status == "green" ? "since " : "") + d.formatted(.relative(presentation: .named)))
        }
        if let m = proc.memory { bits.append(Fmt.bytes(m)) }
        if let c = proc.last_exit_code, c != 0, proc.status != "green" { bits.append("exit \(c)") }
        return bits.joined(separator: " · ")
    }
}

/// The top of every part of Usage: its name, and which part.
struct UsageTop: View {
    @EnvironmentObject var model: AppModel
    private var sub: String {
        switch model.usagePart {
        case .claude: "Claude Code: pacing the 5-hour window"
        case .api: "What your apps spend calling AI"
        case .storage: "Logs and databases growing on this computer"
        }
    }
    var body: some View {
        ScreenHeader(title: "Usage", sub: sub)
        Picker("Show", selection: $model.usagePart) {
            Text("Claude").tag(UsagePart.claude); Text("AI API").tag(UsagePart.api); Text("Storage").tag(UsagePart.storage)
        }.pickerStyle(.segmented)
    }
}

struct UsageView: View {
    @EnvironmentObject var model: AppModel
    @State private var rows: [UsageRow]?
    @State private var uses: AIUses?
    @State private var billed: AIBilled?
    @State private var billedError: String?
    @State private var apiError: String?
    @State private var apiWindow = "30d"
    @State private var error: String?
    @State private var window = "24h"

    var body: some View {
        NavigationStack {
            if model.usagePart == .claude { ClaudeView() } else { apps }
        }
    }

    private var apps: some View {
            ScrollView {
                VStack(spacing: 12) {
                    UsageTop()
                    if model.usagePart == .api {
                        LimitCard()
                        APISection(window: $apiWindow, uses: uses, billed: billed, billedError: billedError, error: apiError) { await loadAPI() }
                    } else {
                    Picker("Window", selection: $window) {
                        Text("24 hours").tag("24h"); Text("7 days").tag("7d"); Text("30 days").tag("30d")
                    }.pickerStyle(.segmented)
                    if let rows {
                        let sorted = rows.sorted { $0.bytes(window) > $1.bytes(window) }.filter { $0.bytes(window) > 0 }
                        let peak = sorted.first?.bytes(window) ?? 1
                        Card(title: "All processes") {
                            Text(Fmt.bytes(sorted.reduce(0) { $0 + $1.bytes(window) }))
                                .font(.system(size: 32, weight: .bold, design: .rounded)).foregroundStyle(PM.text)
                            Text("written in the last \(window == "24h" ? "24 hours" : window == "7d" ? "7 days" : "30 days")")
                                .font(.subheadline).foregroundStyle(PM.muted)
                        }
                        Card {
                            ForEach(sorted.prefix(30)) { r in
                                VStack(alignment: .leading, spacing: 5) {
                                    HStack {
                                        Text(r.project_name).font(.subheadline.weight(.medium)).foregroundStyle(PM.text)
                                        Text(r.process_name).font(.caption).foregroundStyle(PM.faint)
                                        Spacer()
                                        Text(Fmt.bytes(r.bytes(window))).font(.subheadline).monospacedDigit().foregroundStyle(PM.text)
                                    }
                                    GeometryReader { geo in
                                        Capsule().fill(PM.accent.opacity(0.85))
                                            .frame(width: max(geo.size.width * r.bytes(window) / max(peak, 1), 3))
                                    }.frame(height: 4)
                                }
                            }
                        }
                    } else {
                        Placeholder(error: error) { await load() }
                    }
                    }
                }
                .padding(.horizontal, 16).padding(.bottom, 24)
                .frame(maxWidth: 720).frame(maxWidth: .infinity)
            }
            .background(PM.bg)
            .refreshable { if model.usagePart == .api { await loadAPI() } else { await load() } }
            .task(id: "\(model.usagePart)\(apiWindow)") { if model.usagePart == .api { await loadAPI() } else { await load() } }
    }

    private func loadAPI() async {
        let w = apiWindow
        do {
            let u: AIUses = try await API.get("/api/ai/uses?window=\(w)", timeout: 30)
            guard w == apiWindow else { return }        // another range was picked meanwhile
            uses = u
            apiError = nil
        } catch {
            if Task.isCancelled { return }
            apiError = (error as? APIError)?.message ?? "Can't reach procmon."
        }
        do { billed = try await API.get("/api/ai/billed", timeout: 60); billedError = nil }
        catch { if !Task.isCancelled { billedError = (error as? APIError)?.message ?? "Can't reach procmon." } }
    }

    private func load() async {
        do { rows = try await API.get("/api/usage-summary", timeout: 30); error = nil }
        catch { self.error = (error as? APIError)?.message ?? "Can't reach procmon." }
    }
}

struct CloudflareView: View {
    @State private var cf: CloudflareStatus?
    @State private var error: String?

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(spacing: 12) {
                    ScreenHeader(title: "Cloudflare", sub: "The API token and the tunnels")
                    if let cf {
                        Card(title: "API token") {
                            HStack(spacing: 10) {
                                Image(systemName: cf.valid == true ? "checkmark.seal.fill" : "exclamationmark.triangle.fill")
                                    .font(.title2).foregroundStyle(cf.valid == true ? PM.green : PM.red)
                                VStack(alignment: .leading, spacing: 2) {
                                    Text(cf.valid == true ? "Working" : cf.configured == false ? "Not set up" : "Not working")
                                        .font(.headline).foregroundStyle(PM.text)
                                    if let d = Fmt.date(cf.expires_on) {
                                        let days = Calendar.current.dateComponents([.day], from: Date(), to: d).day ?? 0
                                        Text("Expires \(d.formatted(date: .abbreviated, time: .omitted)) · in \(days) days")
                                            .font(.caption).foregroundStyle(days < 30 ? PM.amber : PM.muted)
                                    }
                                }
                            }
                            if let e = cf.error, !e.isEmpty { Text(e).font(.caption).foregroundStyle(PM.red) }
                            if let z = cf.zones, !z.isEmpty {
                                Text("Zones: " + z.joined(separator: ", ")).font(.caption).foregroundStyle(PM.muted)
                            }
                        }
                        ForEach(cf.tunnels ?? []) { t in
                            Card(title: t.name, trailing: t.status?.capitalized) {
                                ForEach(t.hostnames ?? []) { h in
                                    HStack {
                                        Circle().fill(PM.status(t.status ?? "")).frame(width: 6, height: 6)
                                        if let u = URL(string: "https://\(h.hostname)") {
                                            Link(h.hostname, destination: u).font(.subheadline).lineLimit(1)
                                        }
                                        Spacer()
                                        if let s = h.service {
                                            Text(s.replacingOccurrences(of: "http://localhost", with: "")).font(.caption)
                                                .foregroundStyle(PM.faint).lineLimit(1)
                                        }
                                    }
                                }
                                if (t.hostnames ?? []).isEmpty {
                                    Text("No public hostnames").font(.caption).foregroundStyle(PM.faint)
                                }
                            }
                        }
                        Text("Rotating the token stays on the web page.").font(.caption).foregroundStyle(PM.faint)
                    } else {
                        Placeholder(error: error) { await load() }
                    }
                }
                .padding(.horizontal, 16).padding(.bottom, 24)
                .frame(maxWidth: 720).frame(maxWidth: .infinity)
            }
            .background(PM.bg)
            .refreshable { await load() }
            .task { await load() }
        }
    }

    private func load() async {
        do { cf = try await API.get("/api/cloudflare/status", timeout: 30); error = nil }
        catch { self.error = (error as? APIError)?.message ?? "Can't reach procmon." }
    }
}

#if DEBUG
#Preview("Project row") {
    let procs = #"[{"id":"1","name":"ollama","status":"red","desired_state":"stopped"},{"id":"2","name":"server","status":"green","desired_state":"running"}]"#
    let p = try! JSONDecoder().decode(ProjectStatus.self, from: Data(#"{"id":"x","name":"practice-automation","status":"amber","processes":\#(procs)}"#.utf8))
    ScrollView { ProjectRow(p: p).background(PM.card, in: RoundedRectangle(cornerRadius: 18)).padding(16) }.background(PM.bg).preferredColorScheme(.dark)
}
#Preview("Tabs") {
    let m = AppModel()
    TabView(selection: .constant(Tab.usage)) {
        AIView().tabItem { Label("Scoreboard", systemImage: "trophy") }.tag(Tab.ai)
        ProjectsView().tabItem { Label("Projects", systemImage: "square.stack.3d.up") }.tag(Tab.projects)
        UsageView().tabItem { Label("Usage", systemImage: "chart.bar") }.tag(Tab.usage)
        CloudflareView().tabItem { Label("Cloudflare", systemImage: "cloud") }.tag(Tab.cloudflare)
    }.environmentObject(m).tint(PM.accent).preferredColorScheme(.dark)
}
#endif
