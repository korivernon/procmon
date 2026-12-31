// What can be done to one process, here or on another computer: run, start, stop, restart, and change its command,
// folder, schedule and the rest. The same routes the web page's buttons use.
// (Asked 12/31: "where is the option to restart? I should also see all the available options", then "modified command line".)
import SwiftUI

enum Act: String, Identifiable {
    case start, restart, stop, trigger, stopRun = "stop-scheduled"
    var id: String { rawValue }
    var title: String {
        switch self {
        case .start: "Start"
        case .restart: "Restart"
        case .stop: "Stop"
        case .trigger: "Run now"
        case .stopRun: "Stop this run"
        }
    }
    var icon: String {
        switch self {
        case .start, .trigger: "play.fill"
        case .restart: "arrow.clockwise"
        case .stop, .stopRun: "stop.fill"
        }
    }
    var asksFirst: Bool { self == .restart || self == .stop || self == .stopRun }
}

extension ProjectStatus.Proc {
    var scheduled: Bool { run_mode == "scheduled" }
    /// what makes sense right now; nothing for one that's set up to run elsewhere
    var acts: [Act] {
        if elsewhere { return [] }
        if scheduled { return [status == "green" && desired_state == "running" ? .stopRun : .trigger] }
        if status == "green" { return [.restart, .stop] }
        return desired_state == "stopped" ? [.start] : [.start, .stop]      // Stop: procmon gives up trying to start it
    }
}

/// The process as procmon has it now, on this computer or a linked one, and what can be done to it.
enum Control {
    static func fetch(_ id: String, machine: String?) async throws -> ProjectStatus.Proc {
        let projects: [ProjectStatus]
        if let machine {
            let all: [Machine] = try await API.get("/api/nodes", timeout: 30)
            guard let m = all.first(where: { $0.name == machine }) else { throw APIError(message: "\(machine) isn't linked to procmon anymore.") }
            guard m.ok else { throw APIError(message: "\(machine) is offline: \(m.error ?? "it isn't answering").") }
            projects = m.current
        } else { projects = try await API.get("/api/status", timeout: 30) }
        guard let p = projects.flatMap(\.processes).first(where: { $0.id == id }) else { throw APIError(message: "procmon doesn't list this process anymore.") }
        return p
    }

    private static func base(_ id: String, _ machine: String?) -> String {
        (machine.map { "/nodes/" + ($0.addingPercentEncoding(withAllowedCharacters: .alphanumerics) ?? $0) } ?? "") + "/processes/\(id)"
    }

    /// Sends it, then waits until procmon shows it happened. Returns what to say.
    static func run(_ act: Act, _ p: ProjectStatus.Proc, machine: String?) async throws -> String {
        let before = try await fetch(p.id, machine: machine)
        try await API.act(base(p.id, machine) + "/" + act.rawValue)
        if act == .trigger { return "\(p.name) is running now." }
        for _ in 0..<12 {
            try? await Task.sleep(for: .seconds(1.5))
            guard let now = try? await fetch(p.id, machine: machine) else { continue }
            switch act {
            case .restart, .start:
                if now.status == "green", now.last_started_at != before.last_started_at { return "\(p.name) \(act == .start ? "started" : "restarted")." }
            case .stop: if now.status != "green" { return "\(p.name) stopped." }
            default: if !(now.status == "green" && now.desired_state == "running") { return "\(p.name)'s run was stopped." }
            }
        }
        throw APIError(message: act == .stop || act == .stopRun ? "\(p.name) hasn't stopped yet. Look again in a moment."
                       : "\(p.name) was told to \(act.rawValue), but it isn't showing as running. Its log should say why.")
    }

    static func save(_ fields: [String: String], _ p: ProjectStatus.Proc, machine: String?) async throws {
        try await API.act(base(p.id, machine) + "/edit", form: fields)
    }
}

/// Runs one thing at a time and keeps what came of it.
@MainActor
final class ControlState: ObservableObject {
    @Published var busy: Act?
    @Published var asking: Act?
    @Published var editing = false
    @Published var said: String?
    @Published var failed = false

    func tap(_ a: Act, _ p: ProjectStatus.Proc, _ machine: String?, then: (() async -> Void)? = nil) {
        if a.asksFirst { asking = a } else { go(a, p, machine, then: then) }
    }
    func go(_ a: Act, _ p: ProjectStatus.Proc, _ machine: String?, then: (() async -> Void)? = nil) {
        guard busy == nil else { return }
        busy = a; said = nil
        Task {
            do { said = try await Control.run(a, p, machine: machine); failed = false }
            catch { said = (error as? APIError)?.message ?? "procmon didn't answer. Look again before trying once more: it may have gone through."; failed = true }
            await then?()
            busy = nil
        }
    }
}

private struct Asking: ViewModifier {
    @ObservedObject var c: ControlState
    var p: ProjectStatus.Proc
    var machine: String?
    var done: (() async -> Void)?
    func body(content: Content) -> some View {
        let place = machine ?? ProjectsView.hub
        content
            .alert("\(c.asking?.title ?? "") \(p.name)?", isPresented: Binding(get: { c.asking != nil }, set: { if !$0 { c.asking = nil } }), presenting: c.asking) { a in
                Button(a.title, role: a == .restart ? nil : .destructive) { c.go(a, p, machine, then: done) }
                Button("Cancel", role: .cancel) {}
            } message: { a in
                Text(a == .restart ? "It's on \(place) and will be off for a few seconds."
                     : a == .stop ? "It's on \(place) and stays off until you start it again." : "It's on \(place). Its next scheduled run still happens.")
            }
            .sheet(isPresented: $c.editing) { EditSheet(id: p.id, name: p.name, machine: machine, saved: done) }
    }
}

/// The buttons on a process's own page.
struct ControlBar: View {
    var p: ProjectStatus.Proc
    var machine: String?
    var done: () async -> Void
    @StateObject private var c = ControlState()

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 10) {
                ForEach(p.acts) { a in
                    button(a.title, a.icon, tint: a == .stop || a == .stopRun ? PM.red : a == .restart ? PM.accent : PM.green, busy: c.busy == a) {
                        c.tap(a, p, machine, then: done)
                    }
                }
                button("Edit", "slider.horizontal.3", tint: PM.text, busy: false) { c.editing = true }
            }
            .disabled(c.busy != nil)
            if let s = c.said { Text(s).font(.subheadline).foregroundStyle(c.failed ? PM.amber : PM.green) }
        }
        .modifier(Asking(c: c, p: p, machine: machine, done: done))
    }

    private func button(_ title: String, _ icon: String, tint: Color, busy: Bool, tap: @escaping () -> Void) -> some View {
        Button(action: tap) {
            VStack(spacing: 5) {
                if busy { ProgressView().tint(tint).frame(height: 20) } else { Image(systemName: icon).font(.body.weight(.semibold)).frame(height: 20) }
                Text(title).font(.caption.weight(.semibold)).lineLimit(1).minimumScaleFactor(0.8)
            }
            .foregroundStyle(tint)
            .frame(maxWidth: .infinity, minHeight: 58)
            .background(PM.card, in: RoundedRectangle(cornerRadius: 14, style: .continuous))
            .overlay(RoundedRectangle(cornerRadius: 14, style: .continuous).stroke(Color.white.opacity(0.06)))
        }
        .buttonStyle(.plain)
    }
}

/// The same behind a "..." beside a process in a list, with its log.
struct ControlMenu: View {
    var p: ProjectStatus.Proc
    var machine: String?
    var done: (() async -> Void)?
    @StateObject private var c = ControlState()
    @State private var log = false

    var body: some View {
        Menu {
            ForEach(p.acts) { a in
                Button(role: a == .stop || a == .stopRun ? .destructive : nil) { c.tap(a, p, machine, then: done) } label: { Label(a.title, systemImage: a.icon) }
            }
            Divider()
            Button { log = true } label: { Label("Log", systemImage: "text.alignleft") }
            Button { c.editing = true } label: { Label("Edit command and settings", systemImage: "slider.horizontal.3") }
        } label: {
            Group {
                if c.busy != nil { ProgressView() } else { Image(systemName: "ellipsis").font(.body.weight(.semibold)).foregroundStyle(PM.accent) }
            }
            .frame(width: 44, height: 44).contentShape(Rectangle())
        }
        .disabled(c.busy != nil)
        .accessibilityLabel("Options for \(p.name)")
        .modifier(Asking(c: c, p: p, machine: machine, done: done))
        .alert(c.said ?? "", isPresented: Binding(get: { c.said != nil && c.busy == nil }, set: { if !$0 { c.said = nil } })) { Button("OK") {} }
        .sheet(isPresented: $log) { PopUp { LogPage(id: p.id, name: p.name, machine: machine) } }
    }
}

/// Its command, folder, schedule and the rest, as on the web page's Edit.
struct EditSheet: View {
    var id: String
    var name: String
    var machine: String?
    var saved: (() async -> Void)?
    @Environment(\.dismiss) private var dismiss
    @State private var was: ProjectStatus.Proc?
    @State private var f = Fields()
    @State private var problem: String?
    @State private var saving = false

    struct Fields: Equatable {
        var name = "", command = "", folder = "", schedule = "", tables = "", platform = ""
        var autostart = false, liveOnly = false
        init() {}
        init(_ p: ProjectStatus.Proc) {
            name = p.name; command = p.command ?? ""; folder = p.working_dir ?? ""; schedule = p.schedule_cron ?? ""
            tables = p.db_tables ?? ""; platform = p.only_platform ?? ""; autostart = p.autostart ?? false; liveOnly = p.live_only ?? false
        }
    }

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(spacing: 14) {
                    if let was { form(was) } else { Placeholder(error: problem) { await load() } }
                }
                .padding(16).frame(maxWidth: 720).frame(maxWidth: .infinity)
            }
            .background(PM.bg)
            .scrollDismissesKeyboard(.interactively)
            .navigationTitle("Edit \(name)").navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) { Button("Cancel") { dismiss() }.disabled(saving) }
                ToolbarItem(placement: .confirmationAction) {
                    if saving { ProgressView() } else { Button("Save") { save(restart: false) }.disabled(!ready) }
                }
            }
        }
        .interactiveDismissDisabled(saving || changed)
        .preferredColorScheme(.dark)
        .task { if was == nil { await load() } }
    }

    private var changed: Bool { was.map { Fields($0) != f } ?? false }
    private var ready: Bool { changed && !blank(f.name) && !blank(f.command) && !(was?.scheduled == true && blank(f.schedule)) }
    private func blank(_ s: String) -> Bool { s.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty }

    @ViewBuilder private func form(_ p: ProjectStatus.Proc) -> some View {
        if let problem { Text(problem).font(.subheadline).foregroundStyle(PM.amber).frame(maxWidth: .infinity, alignment: .leading) }
        Card(title: "Command", trailing: machine ?? ProjectsView.hub) {
            box($f.command, "Command", lines: 2...10)
            Text("{root} is the projects folder and {python} is Python on the computer it runs on." + (p.scheduled ? "" : " A change takes effect the next time it starts."))
                .font(.caption).foregroundStyle(PM.muted)
            label("Folder"); box($f.folder, "Folder it runs in", lines: 1...4)
            if p.scheduled {
                label("Schedule (cron)"); box($f.schedule, "30 7 * * 1-5", lines: 1...1)
                Text("Minute, hour, day, month, weekday. Used as soon as you save.").font(.caption).foregroundStyle(PM.muted)
            }
        }
        if !p.scheduled, p.status == "green" {
            Button { save(restart: true) } label: {
                Text("Save and restart").font(.subheadline.weight(.semibold)).frame(maxWidth: .infinity, minHeight: 34)
            }
            .buttonStyle(.borderedProminent).tint(PM.accent).disabled(!ready || saving)
        }
        Card(title: "Everything else") {
            label("Name"); box($f.name, "Name", lines: 1...1)
            if !p.scheduled { Toggle("Start it when procmon starts", isOn: $f.autostart).font(.subheadline).foregroundStyle(PM.text) }
            Toggle("Only on the live computer", isOn: $f.liveOnly).font(.subheadline).foregroundStyle(PM.text)
            HStack {
                Text("Runs on").font(.subheadline).foregroundStyle(PM.text)
                Spacer()
                Picker("Runs on", selection: $f.platform) {
                    Text("Any computer").tag(""); Text("Mac only").tag("darwin"); Text("Linux only").tag("linux"); Text("Windows only").tag("windows")
                }.labelsHidden()
            }
            label("Database tables it owns"); box($f.tables, "schema.table, schema.table", lines: 1...6)
        }
    }

    private func label(_ s: String) -> some View { Text(s).font(.caption).foregroundStyle(PM.muted) }
    private func box(_ t: Binding<String>, _ hint: String, lines: ClosedRange<Int>) -> some View {
        TextField(hint, text: t, axis: .vertical).lineLimit(lines)
            .font(.footnote.monospaced()).foregroundStyle(PM.text)
            .textInputAutocapitalization(.never).autocorrectionDisabled().keyboardType(.asciiCapable)
            .accessibilityLabel(hint)
            .padding(12).background(PM.sunken, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
    }

    private func load() async {
        do { let p = try await Control.fetch(id, machine: machine); f = Fields(p); was = p; problem = nil }
        catch { if !Task.isCancelled { problem = (error as? APIError)?.message ?? "Can't reach procmon." } }
    }

    /// The iPhone keyboard turns -- into a dash and straightens nothing: put back what a command needs, unless it was there before.
    static func plain(_ s: String, was: String) -> String {
        var out = s
        for (fancy, simple) in [("\u{2014}", "--"), ("\u{2013}", "--"), ("\u{201C}", "\""), ("\u{201D}", "\""), ("\u{2018}", "'"), ("\u{2019}", "'"), ("\n", " ")]
        where !was.contains(fancy) { out = out.replacingOccurrences(of: fancy, with: simple) }
        return out.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    private func save(restart: Bool) {
        guard let was, !saving else { return }
        saving = true; problem = nil
        var form = ["name": Self.plain(f.name, was: was.name), "command": Self.plain(f.command, was: was.command ?? ""),
                    "working_dir": Self.plain(f.folder, was: was.working_dir ?? ""), "schedule_cron": Self.plain(f.schedule, was: ""),
                    "db_tables": Self.plain(f.tables, was: ""), "only_platform": f.platform]
        if f.autostart { form["autostart"] = "on" }
        if f.liveOnly { form["live_only"] = "on" }
        Task {
            do {
                try await Control.save(form, was, machine: machine)
                if restart {
                    do { _ = try await Control.run(.restart, was, machine: machine) }
                    catch { problem = "Saved. " + ((error as? APIError)?.message ?? "procmon didn't answer about the restart.")
                        await load2(); saving = false; await saved?(); return }
                }
                await saved?()
                dismiss()
            } catch { problem = (error as? APIError)?.message ?? "Can't reach procmon. Nothing may have been saved: open it again to check."; saving = false }
        }
    }
    /// after a save that worked and a restart that didn't: what's saved is the new starting point
    private func load2() async { if let p = try? await Control.fetch(id, machine: machine) { was = p; f = Fields(p) } }
}

#if DEBUG
#Preview("Controls") {
    func p(_ mode: String, _ status: String, _ want: String) -> ProjectStatus.Proc {
        .init(id: mode + status, name: "server", status: status, desired_state: want, run_mode: mode)
    }
    return ScrollView {
        VStack(spacing: 20) {
            ControlBar(p: p("perpetual", "green", "running"), machine: "VSERVER") {}
            ControlBar(p: p("perpetual", "red", "stopped")) {}
            ControlBar(p: p("scheduled", "green", "stopped")) {}
        }.padding(16)
    }.background(PM.bg).preferredColorScheme(.dark)
}
#endif
