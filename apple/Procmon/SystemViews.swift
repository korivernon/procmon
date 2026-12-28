// Projects, Usage and Cloudflare -- procmon's dashboard, usage page and Cloudflare page, read-only. (Starting and
// stopping processes stays on the web page, behind its confirmations.)
import SwiftUI

struct ProjectsView: View {
    @State private var projects: [ProjectStatus]?
    @State private var error: String?
    @State private var filter = "All"

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(spacing: 12) {
                    ScreenHeader(title: "Projects", sub: projects.map(summary))
                    Picker("Show", selection: $filter) {
                        Text("All").tag("All"); Text("Problems").tag("Problems"); Text("Running").tag("Running")
                    }.pickerStyle(.segmented)
                    if let projects {
                        ForEach(shown(projects)) { p in ProjectCard(p: p) }
                        if shown(projects).isEmpty {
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
            .task { await load() }
        }
    }

    private func summary(_ ps: [ProjectStatus]) -> String {
        let procs = ps.flatMap(\.processes)
        let bad = procs.filter { $0.isDown }.count
        return "\(ps.count) projects · \(procs.count) processes" + (bad > 0 ? " · \(bad) down" : "")
    }

    private func shown(_ ps: [ProjectStatus]) -> [ProjectStatus] {
        switch filter {
        case "Problems": return ps.filter { p in p.processes.contains { $0.isDown || ($0.status == "amber" && !$0.elsewhere) } }
        case "Running": return ps.filter { p in p.processes.contains { $0.desired_state == "running" } }
        default: return ps
        }
    }

    private func load() async {
        do { projects = try await API.get("/api/status", timeout: 30); error = nil }
        catch { self.error = (error as? APIError)?.message ?? "Can't reach procmon." }
    }
}

struct ProjectCard: View {
    var p: ProjectStatus
    /// What was tapped; until then a yellow project, or one with something down, is open by itself (asked 12/26).
    @State private var tapped: Bool?
    @State private var shown: ProjectStatus.Proc?
    @State private var page = false
    private var needsLook: Bool {
        !p.processes.allSatisfy(\.elsewhere) && (PM.status(p.status) == PM.amber || p.processes.contains(where: \.isDown))
    }
    private var open: Bool { tapped ?? needsLook }

    var body: some View {
        Card {
            HStack(spacing: 4) {
              Button { page = true } label: {
                HStack(spacing: 10) {
                    Circle().fill(dot).frame(width: 10, height: 10).shadow(color: dot.opacity(0.6), radius: 4)
                    VStack(alignment: .leading, spacing: 2) {
                        Text(p.name).font(.headline).foregroundStyle(PM.text)
                        Text(line).font(.caption).foregroundStyle(PM.muted)
                    }
                    Spacer()
                    if let u = p.usage_24h, !u.isEmpty { Text(u).font(.caption).foregroundStyle(PM.faint) }
                }
                .contentShape(Rectangle())
              }
              .buttonStyle(.plain).accessibilityHint("Opens the project")
              Button { withAnimation(.snappy) { tapped = !open } } label: {
                Image(systemName: "chevron.down").font(.caption.weight(.bold)).foregroundStyle(PM.faint)
                    .rotationEffect(.degrees(open ? 180 : 0)).frame(width: 44, height: 44).contentShape(Rectangle())
              }
              .buttonStyle(.plain).accessibilityLabel(open ? "Hide its processes" : "Show its processes")
              .padding(.trailing, -14).padding(.vertical, -6)
            }
            if open {
                VStack(spacing: 10) {
                    ForEach(p.processes) { proc in
                        Button { shown = proc } label: { ProcessRow(proc: proc) }.buttonStyle(.plain)
                            .accessibilityHint("Opens its details")
                    }
                    if let url = p.public_url, let u = URL(string: url) {
                        Link(destination: u) {
                            Label(u.host() ?? url, systemImage: "arrow.up.right.square").font(.caption)
                        }
                        .frame(maxWidth: .infinity, alignment: .leading)
                    }
                }
                .padding(.top, 2)
            }
        }
        .onChange(of: p.status) { tapped = nil }
        .sheet(item: $shown) { proc in PopUp { ProcessPage(id: proc.id, name: proc.name) } }
        .sheet(isPresented: $page) { PopUp { ProjectPage(id: p.id, name: p.name) } }
    }

    private var dot: Color { p.processes.allSatisfy(\.elsewhere) ? PM.faint : PM.status(p.status) }

    private var line: String {
        let here = p.processes.filter { !$0.elsewhere }
        let up = here.filter { $0.status == "green" }.count
        let away = p.processes.count - here.count
        return here.isEmpty ? "Runs on another computer" : "\(up) of \(here.count) running" + (away > 0 ? " · \(away) elsewhere" : "")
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
        var bits: [String] = []
        if proc.run_mode == "scheduled", let c = proc.schedule_cron { bits.append("Scheduled · \(c)") }
        else if proc.desired_state == "stopped" { bits.append("Stopped") }
        else { bits.append(proc.status == "green" ? "Running" : proc.status == "red" ? "Down" : "Starting") }
        if let s = proc.off_here, !s.isEmpty { bits.append(s) }
        if let d = Fmt.date(proc.status == "green" ? proc.last_started_at : proc.last_stopped_at) {
            bits.append((proc.status == "green" ? "since " : "") + d.formatted(.relative(presentation: .named)))
        }
        if let m = proc.memory { bits.append(Fmt.bytes(m)) }
        if let c = proc.last_exit_code, c != 0, proc.status != "green" { bits.append("exit \(c)") }
        return bits.joined(separator: " · ")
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
            ScrollView {
                VStack(spacing: 12) {
                    ScreenHeader(title: "Usage", sub: model.usagePart == .api ? "What your apps spend calling AI"
                                                                              : "Logs and databases growing on this computer")
                    Picker("Show", selection: $model.usagePart) {
                        Text("AI API").tag(UsagePart.api); Text("Storage").tag(UsagePart.storage)
                    }.pickerStyle(.segmented)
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
