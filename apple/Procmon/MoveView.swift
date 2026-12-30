// Moving a project to another computer, and sending its new code there, from the project's page: pick a computer, see what
// would happen, confirm, then watch the steps. The same as the project's page on the web (move.py, send_update.py).
// (Asked 12/30: "i dont see the move process fucntionality built out".)
import SwiftUI

/// POST /api/move/start, GET /api/move/<id>
struct ProjectMove: Decodable, Identifiable {
    struct Step: Decodable { var at: Double; var text: String }
    var id: String
    var project: String
    var from: String
    var to: String
    var status: String
    var steps: [Step]
    var error: String?
    var started: Double?
    var downtime: Double?

    var running: Bool { status == "running" }
    /// a finished one stays on the page for a day
    var recent: Bool { running || Date.now.timeIntervalSince1970 - (started ?? 0) < 86_400 }
    var label: (String, Color) {
        switch status {
        case "running": ("Moving", PM.accent)
        case "done": ("Done", PM.green)
        case "back": ("Went back", PM.amber)
        case "failed": ("Not moved", PM.red)
        default: (status, PM.muted)
        }
    }
}

struct MoveAnswer: Decodable { var move: ProjectMove }

/// GET /api/move/options/<project>
struct MoveOptions: Decodable {
    struct Place: Decodable, Identifiable { var name: String; var online: Bool; var id: String { name } }
    var from: String
    var computers: [Place]
    var stays: Bool
    var move: ProjectMove?
}

/// POST /api/move/check: what would happen; changes nothing
struct MovePlan: Decodable {
    var from: String
    var to: String
    var block: [String]
    var notes: [String]
    var host: String?
    var files: Int
    var bytes: Double
    var db_bytes: Double
    var schemas: [String]
}

/// GET /api/code/<project>: only for one that runs on another computer
struct CodeStatus: Decodable {
    struct Commit: Decodable { var commit: String; var text: String }
    struct Last: Decodable { var at: Double; var status: String; var text: String }
    var to: String
    var head: String
    var same: Bool
    var waiting: [Commit]
    var uncommitted: Int
    var auto: Bool
    var auto_branch: String?
    var last: Last?
    var sending: Bool
}

/// The cards on a project's page: Move to…, the move under way, and the code on the computer it was moved to.
struct MoveCards: View {
    var project: String
    @State private var options: MoveOptions?
    @State private var code: CodeStatus?
    @State private var picking = false
    @State private var busy = false
    @State private var problem: String?

    private var path: String { project.addingPercentEncoding(withAllowedCharacters: .alphanumerics) ?? project }
    private var places: [MoveOptions.Place] { options?.computers.filter(\.online) ?? [] }

    var body: some View {
        VStack(spacing: 14) {
            if let o = options {
                if let m = o.move, m.recent { MoveSteps(m: m) }
                if !o.stays, o.move?.running != true { moveCard(o) }
            }
            if let code { codeCard(code) }
        }
        .task {
            while !Task.isCancelled {
                await load()
                try? await Task.sleep(for: .seconds(options?.move?.running == true || code?.sending == true ? 2 : 15))
            }
        }
        .sheet(isPresented: $picking) {
            if let o = options {
                MoveSheet(project: project, from: o.from, places: places) { m in options?.move = m }
            }
        }
    }

    private func moveCard(_ o: MoveOptions) -> some View {
        Card(title: "Where it runs", trailing: o.from) {
            if places.isEmpty {
                Text("None of your other computers is on right now, so there's nowhere to move it.")
                    .font(.subheadline).foregroundStyle(PM.muted)
            } else {
                Button { picking = true } label: {
                    DrillRow(icon: "arrow.left.arrow.right", title: "Move to…", value: places.map(\.name).joined(separator: ", "))
                }.buttonStyle(.plain)
            }
        }
    }

    private func codeCard(_ c: CodeStatus) -> some View {
        Card(title: "Code on \(c.to)") {
            if c.sending, let l = c.last {
                HStack(spacing: 8) { ProgressView().controlSize(.small); Text(l.text + "…") }.font(.subheadline).foregroundStyle(PM.text)
            } else {
                Text(c.same ? "It has your newest commit (\(c.head))." : "\(c.waiting.count) commit\(c.waiting.count == 1 ? "" : "s") waiting to be sent:")
                    .font(.subheadline).foregroundStyle(PM.text)
            }
            if !c.same {
                ForEach(c.waiting.prefix(5), id: \.commit) { Text($0.text).font(.caption).foregroundStyle(PM.muted).lineLimit(2) }
                if c.waiting.count > 5 { Text("and \(c.waiting.count - 5) more").font(.caption).foregroundStyle(PM.muted) }
            }
            if let l = c.last, l.status == "failed" {
                Text("Last try: " + l.text).font(.subheadline).foregroundStyle(PM.red)
            } else if let l = c.last, l.status == "done" {
                Text("\(l.text), \(Date(timeIntervalSince1970: l.at).formatted(date: .abbreviated, time: .shortened))")
                    .font(.caption).foregroundStyle(PM.muted)
            }
            if c.uncommitted > 0 {
                Text("\(c.uncommitted) edited file\(c.uncommitted == 1 ? "" : "s") not committed yet, so not sent.")
                    .font(.caption).foregroundStyle(PM.muted)
            }
            if let problem { Text(problem).font(.caption).foregroundStyle(PM.red) }
            if !c.same, !c.sending {
                Button { Task { await ask("/send") } } label: { Text("Send update").frame(maxWidth: .infinity) }
                    .buttonStyle(.borderedProminent).tint(PM.accent).disabled(busy)
            }
            Divider().overlay(PM.card2)
            Toggle(isOn: Binding(get: { c.auto }, set: { on in Task { await ask("/auto", ["on": on]) } })) {
                VStack(alignment: .leading, spacing: 2) {
                    Text("Send by itself").font(.subheadline.weight(.medium)).foregroundStyle(PM.text)
                    Text("After each commit" + (c.auto ? " on \(c.auto_branch ?? "main")" : "")).font(.caption).foregroundStyle(PM.muted)
                }
            }.tint(PM.green).disabled(busy)
        }
    }

    private func load() async {
        if let o: MoveOptions = try? await API.get("/api/move/options/\(path)", timeout: 30) { options = o }
        do { code = try await API.get("/api/code/\(path)", timeout: 30) }
        catch let e as APIError where !e.signedOut { code = nil }       // it runs here, so there's nothing to send
        catch {}
    }

    private func ask(_ what: String, _ body: [String: Any] = [:]) async {
        busy = true
        defer { busy = false }
        do { _ = try await API.request("/api/code/\(path)\(what)", method: "POST", body: body, timeout: 60); problem = nil }
        catch { problem = (error as? APIError)?.message ?? "Can't reach procmon." }
        await load()
    }
}

/// A move's steps as they happen, and how it ended.
struct MoveSteps: View {
    var m: ProjectMove
    var body: some View {
        let (text, color) = m.label
        Card(title: "Move from \(m.from) to \(m.to)") {
            HStack(spacing: 8) {
                if m.running { ProgressView().controlSize(.small) } else { Circle().fill(color).frame(width: 9, height: 9) }
                Text(text + (m.downtime.map { " · off for \(Int($0.rounded())) s" } ?? "")).font(.headline).foregroundStyle(color)
            }
            ForEach(Array(m.steps.enumerated()), id: \.offset) { i, s in
                HStack(alignment: .firstTextBaseline, spacing: 10) {
                    Text(Date(timeIntervalSince1970: s.at).formatted(date: .omitted, time: .shortened))
                        .font(.caption).monospacedDigit().foregroundStyle(PM.faint)
                    Text(s.text).font(.subheadline).foregroundStyle(i == m.steps.count - 1 ? PM.text : PM.muted)
                }
            }
            if let e = m.error, !e.isEmpty, m.steps.last?.text.contains(e) != true {
                Text(e).font(.subheadline).foregroundStyle(color)
            }
        }
    }
}

/// Pick a computer, read what would happen, then move it.
struct MoveSheet: View {
    var project: String
    var from: String
    var places: [MoveOptions.Place]
    var started: (ProjectMove) -> Void
    @Environment(\.dismiss) private var dismiss
    @State private var to: String?
    @State private var plan: MovePlan?
    @State private var problem: String?
    @State private var starting = false

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(spacing: 14) {
                    Card(title: "Move it to", trailing: "On \(from) now") {
                        ForEach(places) { c in
                            Button { to = c.name } label: {
                                HStack {
                                    Image(systemName: to == c.name ? "checkmark.circle.fill" : "circle")
                                        .foregroundStyle(to == c.name ? PM.accent : PM.faint)
                                    Text(c.name).foregroundStyle(PM.text)
                                    Spacer()
                                }.font(.body).padding(.vertical, 4).contentShape(Rectangle())
                            }
                            .buttonStyle(.plain).disabled(starting)
                            .accessibilityAddTraits(to == c.name ? .isSelected : [])
                        }
                    }
                    if let problem { box(problem, [], PM.red) }
                    else if let plan { read(plan) }
                    else if let to { HStack(spacing: 8) { ProgressView(); Text("Checking \(to)…").foregroundStyle(PM.muted) }.padding(.top, 8) }
                }
                .padding(16).frame(maxWidth: 720).frame(maxWidth: .infinity)
            }
            .background(PM.bg)
            .navigationTitle("Move \(project)").navigationBarTitleDisplayMode(.inline)
            .toolbar { ToolbarItem(placement: .cancellationAction) { Button("Cancel") { dismiss() }.disabled(starting) } }
            .safeAreaInset(edge: .bottom) {
                Button { Task { await start() } } label: {
                    Text(starting ? "Starting…" : to.map { "Move to \($0)" } ?? "Pick a computer").frame(maxWidth: .infinity).padding(.vertical, 6)
                }
                .buttonStyle(.borderedProminent).tint(PM.accent)
                .disabled(starting || problem != nil || plan == nil || plan?.block.isEmpty == false)
                .padding(16).background(PM.bg)
            }
        }
        .preferredColorScheme(.dark)
        .interactiveDismissDisabled(starting)
        .task(id: to) { await check() }             // picking another computer drops the check of the last one
    }

    @ViewBuilder fileprivate func read(_ p: MovePlan) -> some View {
        if p.block.isEmpty {
            box("Ready to move to \(p.to)", [
                "\(p.files.formatted()) files (\(size(p.bytes)))" + (p.schemas.isEmpty ? "" : " and its database (\(size(p.db_bytes)))")
                    + " are copied first, while it keeps running.",
                "Then it's off for a short while as it switches over" + ((p.host ?? "").isEmpty ? "." : ", and \(p.host!) follows it."),
                "If it doesn't work there, it goes back to \(p.from) by itself. The copy on \(p.from) is stopped and kept."], PM.green)
        } else { box("It can't move to \(p.to) yet", p.block, PM.red) }
        if !p.notes.isEmpty { box("Good to know", p.notes, PM.amber) }
    }

    private func box(_ head: String, _ items: [String], _ color: Color) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(head).font(.headline).foregroundStyle(PM.text)
            ForEach(items, id: \.self) { t in
                HStack(alignment: .firstTextBaseline, spacing: 8) { Text("•"); Text(t) }.font(.subheadline).foregroundStyle(PM.text)
            }
        }
        .padding(14).frame(maxWidth: .infinity, alignment: .leading)
        .background(color.opacity(0.14), in: RoundedRectangle(cornerRadius: 14, style: .continuous))
    }

    private func size(_ b: Double) -> String { b < 1e6 ? "under 1 MB" : Fmt.bytes(b) }

    private func check() async {
        plan = nil; problem = nil
        guard let to else { return }
        do {
            let d = try await API.request("/api/move/check", method: "POST", body: ["project": project, "to": to], timeout: 95)
            let p = try JSONDecoder().decode(MovePlan.self, from: d)
            if !Task.isCancelled { plan = p }
        } catch { if !Task.isCancelled { problem = (error as? APIError)?.message ?? "Can't reach procmon." } }
    }

    private func start() async {
        guard let to else { return }
        starting = true
        do {
            let d = try await API.request("/api/move/start", method: "POST", body: ["project": project, "to": to], timeout: 95)
            started(try JSONDecoder().decode(MoveAnswer.self, from: d).move)
            dismiss()
        } catch { problem = (error as? APIError)?.message ?? "Can't reach procmon."; starting = false }
    }
}

#if DEBUG
#Preview("Move steps") {
    let now = Date.now.timeIntervalSince1970
    ScrollView {
        VStack(spacing: 14) {
            MoveSteps(m: ProjectMove(id: "a", project: "topgun-towing", from: "MacBook Pro", to: "VSERVER", status: "running",
                                     steps: [.init(at: now - 60, text: "Checking MacBook Pro and VSERVER"),
                                             .init(at: now - 30, text: "Copying 212 files and its database to Harbor, encrypted. It keeps running on MacBook Pro.")]))
            MoveSteps(m: ProjectMove(id: "b", project: "topgun-towing", from: "MacBook Pro", to: "VSERVER", status: "done",
                                     steps: [.init(at: now, text: "It runs on VSERVER now")], downtime: 21))
        }.padding(16)
    }.background(PM.bg).preferredColorScheme(.dark)
}
#Preview("Ready to move") {
    let v = MoveSheet(project: "topgun-towing", from: "MacBook Pro", places: [.init(name: "VSERVER", online: true)]) { _ in }
    let p = MovePlan(from: "MacBook Pro", to: "VSERVER", block: [], notes: ["Its log starts fresh there."], host: "topgun.example.com",
                     files: 212, bytes: 48_000_000, db_bytes: 9_000_000, schemas: ["topgun"])
    ScrollView { VStack(spacing: 14) { v.read(p) }.padding(16) }.background(PM.bg).preferredColorScheme(.dark)
}
#Preview("Pick a computer") {
    MoveSheet(project: "topgun-towing", from: "MacBook Pro", places: [.init(name: "VSERVER", online: true), .init(name: "birkbluff", online: true)]) { _ in }
}
#endif
