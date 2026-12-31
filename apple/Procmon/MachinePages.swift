// A project or process on another computer (birkbluff, VSERVER...), from what that computer's procmon last reported to
// this one: how it's doing and its log. Load, crashes and history stay with the computer it runs on. Its buttons are in Controls.swift.
// (Asked 12/29: "why dont i see birkbluff processes hwre".)
import SwiftUI

struct MachineProjectPage: View {
    var machine: String
    var p: ProjectStatus
    var body: some View {
        ScrollView {
            VStack(spacing: 14) {
                Card(title: "Processes", trailing: machine) {
                    ForEach(p.processes) { proc in
                        HStack(spacing: 4) {
                            NavigationLink { MachineProcessPage(machine: machine, project: p, start: proc) } label: { ProcessRow(proc: proc) }
                                .buttonStyle(.plain)
                            ControlMenu(p: proc, machine: machine)
                        }
                    }
                    if p.processes.isEmpty { Text("It has no processes.").font(.subheadline).foregroundStyle(PM.muted) }
                }
                MoveCards(project: p.name)
                if let url = p.public_url, let u = URL(string: url) {
                    Card { Link(destination: u) { DrillRow(icon: "safari", title: "Open its site", value: u.host() ?? "") }.buttonStyle(.plain) }
                }
            }
            .padding(.horizontal, 16).padding(.vertical, 12)
            .frame(maxWidth: 720).frame(maxWidth: .infinity)
        }
        .background(PM.bg)
        .navigationTitle(p.name).navigationBarTitleDisplayMode(.inline)
    }
}

struct MachineProcessPage: View {
    var machine: String
    var project: ProjectStatus
    var start: ProjectStatus.Proc
    @State private var latest: ProjectStatus.Proc?
    @State private var problem: String?

    var body: some View {
        let p = latest ?? start
        let color = p.elsewhere ? PM.faint : PM.status(p.status)
        ScrollView {
            VStack(spacing: 14) {
                if let problem { Text(problem).font(.caption).foregroundStyle(PM.amber) }
                Card {
                    HStack(spacing: 10) {
                        Circle().fill(color).frame(width: 12, height: 12).shadow(color: color.opacity(0.6), radius: 5)
                        Text(state(p)).font(.system(.title2, design: .rounded).weight(.bold)).foregroundStyle(PM.text)
                    }
                    VStack(alignment: .leading, spacing: 4) {
                        ForEach(lines(p), id: \.self) { Text($0).font(.subheadline).foregroundStyle(PM.muted) }
                    }
                    if p.awaiting_restart_confirmation == true {
                        Text("It crashed and is waiting for your OK to start again.").font(.subheadline).foregroundStyle(PM.amber)
                    }
                }
                ControlBar(p: p, machine: machine) { await load() }
                Card {
                    NavigationLink { LogPage(id: p.id, name: p.name, machine: machine) } label: {
                        DrillRow(icon: "text.alignleft", title: "Log", value: "Latest lines")
                    }.buttonStyle(.plain)
                    if let url = project.public_url, let u = URL(string: url) {
                        Divider().overlay(PM.card2)
                        Link(destination: u) { DrillRow(icon: "safari", title: "Open its site", value: u.host() ?? "") }.buttonStyle(.plain)
                    }
                }
                if let cmd = p.command {
                    Card(title: "Command") {
                        Text(cmd).font(.footnote.monospaced()).foregroundStyle(PM.text).textSelection(.enabled)
                        if let w = p.working_dir, !w.isEmpty { Text("In \(w)").font(.caption.monospaced()).foregroundStyle(PM.muted) }
                    }
                }
            }
            .padding(.horizontal, 16).padding(.vertical, 12)
            .frame(maxWidth: 720).frame(maxWidth: .infinity)
        }
        .background(PM.bg)
        .navigationTitle(start.name).navigationBarTitleDisplayMode(.inline)
        .refreshable { await load() }
        .task {
            while !Task.isCancelled {
                await load()
                try? await Task.sleep(for: .seconds(15))
            }
        }
    }

    private func state(_ p: ProjectStatus.Proc) -> String {
        if p.elsewhere { return (p.runs_on ?? "").isEmpty ? "Not on this computer" : "Runs on \(p.runs_on!)" }
        if p.status == "green" { return "Running" }
        if p.run_mode == "scheduled" { return p.status == "red" ? "Last run failed" : "Waiting for its next run" }
        if p.desired_state == "stopped" { return "Stopped" }
        return p.status == "red" ? "Down" : "Starting"
    }

    private func lines(_ p: ProjectStatus.Proc) -> [String] {
        var out = ["\(project.name) · \(machine)"]
        func when(_ s: String?) -> String? {
            Fmt.date(s).map { "\($0.formatted(date: .abbreviated, time: .shortened)) (\($0.formatted(.relative(presentation: .named))))" }
        }
        if p.run_mode == "scheduled", let c = p.schedule_cron { out.append("Schedule: \(c)") }
        if let t = when(p.last_started_at) { out.append((p.run_mode == "scheduled" ? "Last ran " : "Started ") + t) }
        if p.status != "green", let t = when(p.last_stopped_at) { out.append("Stopped " + t) }
        if p.status != "green", let c = p.last_exit_code, c != 0 { out.append("The last run ended with exit code \(c)") }
        if let b = p.log_bytes_24h, !b.isEmpty { out.append("Log in the last 24 hours: \(b)") }
        return out
    }

    private func load() async {
        do {
            let all: [Machine] = try await API.get("/api/nodes", timeout: 30)
            guard let m = all.first(where: { $0.name == machine }) else { problem = "\(machine) isn't linked to procmon anymore."; return }
            guard m.ok else { problem = "\(machine) is offline: \(m.error ?? "it isn't answering"). This is what it last said."; return }
            if let p = m.current.flatMap(\.processes).first(where: { $0.id == start.id }) { latest = p; problem = nil }
            else { problem = "\(machine) doesn't list this process anymore." }
        } catch { if !Task.isCancelled { problem = (error as? APIError)?.message ?? "Can't reach procmon." } }
    }
}
