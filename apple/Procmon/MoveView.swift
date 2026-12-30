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

/// GET /api/standby/<project>: the computer that can take it over (standby.py)
struct StandbyOptions: Decodable {
    var from: String
    var computers: [String]
    var hub: String
    var stays: Bool
    var standby: Standby?
}

/// Both computers at once, on one database (hot.py).
struct HotState: Decodable {
    struct Side: Decodable { var name: String; var ok: Bool; var why: String }
    var status: String
    var step: String?
    var error: String?
    var sides: [Side]
    var going: Bool { status == "starting" || status == "stopping" }
}

struct Standby: Decodable {
    var from: String
    var to: String
    var every: Int
    var ready: Bool
    var copying: Bool?
    var copied_at: Double?
    var error: String?
    var down_since: Double?
    var down_why: String?
    var fence: String?
    var behind: Bool
    var hot: HotState?

    var label: (String, Color) {
        if down_since != nil { return ("Main one down", PM.red) }
        if fence != nil { return ("Waiting", PM.amber) }
        if error != nil { return ("Copy failed", PM.red) }
        if !ready { return ("Setting up", PM.accent) }
        if behind { return ("Behind", PM.amber) }
        guard let hot, hot.status == "on" else { return ("Ready", PM.green) }
        return hot.sides.allSatisfy(\.ok) ? ("On both", PM.green) : ("One is out", PM.amber)
    }
    var often: String { every == 60 ? "every hour" : "every \(every) minutes" }
    var lastCopy: String? { copied_at.map { Date(timeIntervalSince1970: $0).formatted(.relative(presentation: .named)) } }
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
            StandbyCard(project: project, path: path, moving: options?.move?.running == true) { m in options?.move = m }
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

/// A colored panel with a heading and points.
struct MoveBox: View {
    var head: String
    var items: [String]
    var color: Color
    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(head).font(.headline).foregroundStyle(PM.text)
            ForEach(items, id: \.self) { t in
                HStack(alignment: .firstTextBaseline, spacing: 8) { Text("•"); Text(t) }.font(.subheadline).foregroundStyle(PM.text)
            }
        }
        .padding(14).frame(maxWidth: .infinity, alignment: .leading)
        .background(color.opacity(0.14), in: RoundedRectangle(cornerRadius: 14, style: .continuous))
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
                    if let problem { MoveBox(head: problem, items: [], color: PM.red) }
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
            MoveBox(head: "Ready to move to \(p.to)", items: [
                "\(p.files.formatted()) files (\(Self.size(p.bytes)))" + (p.schemas.isEmpty ? "" : " and its database (\(Self.size(p.db_bytes)))")
                    + " are copied first, while it keeps running.",
                "Then it's off for a short while as it switches over" + ((p.host ?? "").isEmpty ? "." : ", and \(p.host!) follows it."),
                "If it doesn't work there, it goes back to \(p.from) by itself. The copy on \(p.from) is stopped and kept."], color: PM.green)
        } else { MoveBox(head: "It can't move to \(p.to) yet", items: p.block, color: PM.red) }
        if !p.notes.isEmpty { MoveBox(head: "Good to know", items: p.notes, color: PM.amber) }
    }

    static func size(_ b: Double) -> String { b < 1e6 ? "under 1 MB" : Fmt.bytes(b) }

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

/// The computer that can take it over: how fresh its copy is, and the switch.
struct StandbyCard: View {
    var project: String
    var path: String
    var moving: Bool
    var switched: (ProjectMove) -> Void
    @State private var o: StandbyOptions?
    @State private var choosing = false
    @State private var asking: Ask?
    @State private var busy = false
    @State private var problem: String?
    @State private var hotNotes: [String] = []
    enum Ask: Identifiable { case flip, off, both, one; var id: Self { self } }

    var body: some View {
        Group {
            if let o, !o.stays, !moving { card(o) }
        }
        .task(id: moving) {
            while !Task.isCancelled {
                if let n: StandbyOptions = try? await API.get("/api/standby/\(path)", timeout: 30) { o = n }
                try? await Task.sleep(for: .seconds(o?.standby?.ready == false || o?.standby?.copying == true || o?.standby?.hot?.going == true ? 4 : 15))
            }
        }
        .sheet(isPresented: $choosing) {
            if let o { StandbySheet(project: project, path: path, o: o) { s in self.o?.standby = s } }
        }
        .alert(item: $asking) { a in question(a) }
    }

    private func question(_ a: Ask) -> Alert {
        let s = o?.standby, from = s?.from ?? "", to = s?.to ?? ""
        switch a {
        case .flip:
            return Alert(title: Text("Switch to \(to)?"), message: Text(s?.down_since != nil
                ? "Anything saved after the last copy (\(s?.lastCopy ?? "")) stays on \(from) if it can't be reached."
                : "The last changes are copied first. It's off for a short while."),
                primaryButton: .default(Text("Switch")) { Task { await send("/switch") } }, secondaryButton: .cancel())
        case .off:
            return Alert(title: Text("Turn standby off?"), message: Text("The copy on \(to) is deleted. \(project) keeps running on \(from)."),
                primaryButton: .destructive(Text("Turn off")) { Task { await send("/off") } }, secondaryButton: .cancel())
        case .both:
            return Alert(title: Text("Run on both at once?"), message: Text("This makes a Cloudflare tunnel both share, and a private, encrypted connection from \(to) to its own tables in \(from)'s database."
                + (hotNotes.isEmpty ? "" : "\n\nGood to know: " + hotNotes.joined(separator: "; ") + ".")),
                primaryButton: .default(Text("Run on both")) { Task { await send("/hot", ["on": true]) } }, secondaryButton: .cancel())
        case .one:
            return Alert(title: Text("Run on \(from) only?"), message: Text("\(to) stays its standby."),
                primaryButton: .default(Text("Use one")) { Task { await send("/hot", ["on": false]) } }, secondaryButton: .cancel())
        }
    }

    /// Both at once: the switch, and how each one is doing.
    @ViewBuilder private func both(_ s: Standby, _ h: HotState) -> some View {
        Divider().padding(.vertical, 2)
        Toggle(isOn: Binding(get: { h.status == "on" || h.status == "starting" }, set: { on in
            if on { Task { await checkBoth() } } else { asking = .one }
        })) {
            VStack(alignment: .leading, spacing: 2) {
                Text("Run on both at once").font(.subheadline.weight(.semibold)).foregroundStyle(PM.text)
                Text(h.status == "on" ? "Visitors go to whichever one works." : "If one stops, visitors go to the other by themselves.")
                    .font(.caption).foregroundStyle(PM.muted)
            }
        }.tint(PM.green).disabled(busy || h.going)
        if let step = h.step {
            HStack(spacing: 8) { ProgressView().controlSize(.small); Text(step) }.font(.caption).foregroundStyle(PM.muted)
        }
        if h.status == "on" {
            ForEach(h.sides, id: \.name) { x in
                HStack(alignment: .firstTextBaseline, spacing: 8) {
                    Circle().fill(x.ok ? PM.green : PM.red).frame(width: 7, height: 7)
                    Text(x.ok ? "\(x.name): serving" : "\(x.name): out, \(x.why)").font(.caption).foregroundStyle(PM.text)
                }
            }
            Text("Both use \(s.from)'s database. If \(s.from) itself goes down, you still tap Switch.").font(.caption).foregroundStyle(PM.muted)
        }
        if h.status == "failed", let e = h.error { Text("Not turned on: \(e)").font(.caption).foregroundStyle(PM.red) }
    }

    private func checkBoth() async {
        busy = true
        defer { busy = false }
        struct Answer: Decodable { var block: [String]; var notes: [String] }
        do {
            let a = try JSONDecoder().decode(Answer.self, from: try await API.request("/api/standby/\(path)/hot", method: "POST", body: [:], timeout: 95))
            problem = a.block.isEmpty ? nil : "Not possible: " + a.block.joined(separator: "; ")
            hotNotes = a.notes
            if a.block.isEmpty { asking = .both }
        } catch { problem = (error as? APIError)?.message ?? "Can't reach procmon." }
    }

    @ViewBuilder func card(_ o: StandbyOptions) -> some View {
        Card(title: "Standby") {
            if let s = o.standby {
                HStack(spacing: 8) {
                    Circle().fill(s.label.1).frame(width: 9, height: 9)
                    Text(s.label.0).font(.headline).foregroundStyle(s.label.1)
                }
                Text("Runs on \(s.from). \(s.to) is the standby, copied \(s.often).").font(.subheadline).foregroundStyle(PM.text)
                if let d = s.down_since {
                    Text("Down since \(Date(timeIntervalSince1970: d).formatted(date: .omitted, time: .shortened)): \(s.down_why ?? "").")
                        .font(.subheadline).foregroundStyle(PM.text)
                }
                if let f = s.fence {
                    Text("\(f) is off. When it's back it's told to stop its own copy, then it gets a fresh one.").font(.caption).foregroundStyle(PM.muted)
                } else if s.copying == true {
                    HStack(spacing: 8) { ProgressView().controlSize(.small); Text(s.ready ? "Copying now" : "Making the first copy") }
                        .font(.caption).foregroundStyle(PM.muted)
                }
                if let l = s.lastCopy { Text("Last copy: \(l)").font(.caption).foregroundStyle(PM.muted) }
                if let e = s.error { Text("Last try: \(e)").font(.caption).foregroundStyle(PM.red) }
                if s.ready {
                    let flip = Button { asking = .flip } label: { Text("Switch to \(s.to)").frame(maxWidth: .infinity).padding(.vertical, 3) }.disabled(busy)
                    if s.down_since != nil { flip.buttonStyle(.borderedProminent).tint(PM.red) }
                    else { flip.buttonStyle(.bordered).tint(PM.accent) }
                }
                if s.fence == nil {
                    HStack {
                        if s.down_since == nil {
                            Button("Copy now") { Task { await send("/copy") } }
                            Spacer()
                        }
                        Button("Change") { choosing = true }
                        Spacer()
                        Button("Turn off", role: .destructive) { asking = .off }
                    }.font(.subheadline).buttonStyle(.borderless).padding(.top, 2).disabled(busy)
                    if let h = s.hot, s.ready || h.status == "on" || h.going { both(s, h) }
                }
            } else {
                Text("Keep a copy on another computer, ready to take over if this one goes down.").font(.subheadline).foregroundStyle(PM.muted)
                if o.computers.isEmpty {
                    Text("None of your other computers is on right now.").font(.caption).foregroundStyle(PM.muted)
                } else {
                    Button { choosing = true } label: {
                        DrillRow(icon: "externaldrive.badge.checkmark", title: "Choose a standby", value: o.computers.joined(separator: ", "))
                    }.buttonStyle(.plain)
                }
            }
            if let problem { Text(problem).font(.caption).foregroundStyle(PM.red) }
        }
    }

    private func send(_ what: String, _ body: [String: Any] = [:]) async {
        busy = true
        defer { busy = false }
        struct Answer: Decodable { var move: ProjectMove?; var left: String? }
        do {
            let a = try JSONDecoder().decode(Answer.self, from: try await API.request("/api/standby/\(path)\(what)", method: "POST", body: body, timeout: 95))
            problem = (a.left ?? "").isEmpty ? nil : a.left
            if let m = a.move { switched(m) }
            if let n: StandbyOptions = try? await API.get("/api/standby/\(path)", timeout: 30) { o = n }
        } catch { problem = (error as? APIError)?.message ?? "Can't reach procmon." }
    }
}

/// Pick the standby and how often it's copied.
struct StandbySheet: View {
    var project: String
    var path: String
    var o: StandbyOptions
    var set: (Standby) -> Void
    @Environment(\.dismiss) private var dismiss
    @State private var to: String?
    @State private var every = 15
    @State private var plan: MovePlan?
    @State private var problem: String?
    @State private var saving = false
    private var same: Bool { to != nil && to == o.standby?.to }

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(spacing: 14) {
                    Card(title: "Standby computer", trailing: "Runs on \(o.from)") {
                        ForEach(o.computers, id: \.self) { c in
                            Button { to = c } label: {
                                HStack {
                                    Image(systemName: to == c ? "checkmark.circle.fill" : "circle").foregroundStyle(to == c ? PM.accent : PM.faint)
                                    Text(c).foregroundStyle(PM.text)
                                    Spacer()
                                    if c == o.standby?.to { Text("Now").font(.caption).foregroundStyle(PM.muted) }
                                }.font(.body).padding(.vertical, 4).contentShape(Rectangle())
                            }.buttonStyle(.plain).disabled(saving).accessibilityAddTraits(to == c ? .isSelected : [])
                        }
                        if o.from != o.hub {
                            Text("\(o.hub) isn't offered: its folder is where the code is edited.").font(.caption).foregroundStyle(PM.muted)
                        }
                    }
                    Card(title: "Copy it") {
                        Picker("Copy it", selection: $every) { Text("5 min").tag(5); Text("15 min").tag(15); Text("Every hour").tag(60) }.pickerStyle(.segmented)
                    }
                    if let problem { MoveBox(head: problem, items: [], color: PM.red) }
                    else if let plan { read(plan) }
                    else if let to, !same { HStack(spacing: 8) { ProgressView(); Text("Checking \(to)…").foregroundStyle(PM.muted) }.padding(.top, 8) }
                }
                .padding(16).frame(maxWidth: 720).frame(maxWidth: .infinity)
            }
            .background(PM.bg)
            .navigationTitle("Standby").navigationBarTitleDisplayMode(.inline)
            .toolbar { ToolbarItem(placement: .cancellationAction) { Button("Cancel") { dismiss() }.disabled(saving) } }
            .safeAreaInset(edge: .bottom) {
                Button { Task { await save() } } label: {
                    Text(saving ? "Setting it up…" : to == nil ? "Pick a computer" : same ? "Save" : "Set it up").frame(maxWidth: .infinity).padding(.vertical, 6)
                }
                .buttonStyle(.borderedProminent).tint(PM.accent)
                .disabled(saving || !same && (problem != nil || plan == nil || plan?.block.isEmpty == false))
                .padding(16).background(PM.bg)
            }
        }
        .preferredColorScheme(.dark).interactiveDismissDisabled(saving)
        .onAppear { to = o.standby?.to; every = o.standby?.every ?? 15 }
        .task(id: to) { await check() }
    }

    @ViewBuilder private func read(_ p: MovePlan) -> some View {
        if p.block.isEmpty {
            MoveBox(head: "\(p.to) can take over", items: [
                "\(p.files.formatted()) files (\(MoveSheet.size(p.bytes)))" + (p.schemas.isEmpty ? "" : " and its database (\(MoveSheet.size(p.db_bytes)))")
                    + " are copied there. After that, only what changed.",
                "You get a text and an email if it goes down. Nothing switches until you say so.",
                "Whatever was saved after the last copy can be missing if the main one dies."]
                + (o.standby.map { ["The copy on \($0.to) is deleted."] } ?? []), color: PM.green)
        } else { MoveBox(head: "\(p.to) can't be its standby yet", items: p.block, color: PM.red) }
        if !p.notes.isEmpty { MoveBox(head: "Good to know", items: p.notes, color: PM.amber) }
    }

    private func check() async {
        plan = nil; problem = nil
        guard let to, !same else { return }
        do {
            let d = try await API.request("/api/standby/\(path)/check", method: "POST", body: ["to": to], timeout: 95)
            let p = try JSONDecoder().decode(MovePlan.self, from: d)
            if !Task.isCancelled { plan = p }
        } catch { if !Task.isCancelled { problem = (error as? APIError)?.message ?? "Can't reach procmon." } }
    }

    private func save() async {
        guard let to else { return }
        saving = true
        struct Answer: Decodable { var standby: Standby }
        do {
            let d = try await API.request("/api/standby/\(path)/set", method: "POST", body: ["to": to, "every": every], timeout: 95)
            set(try JSONDecoder().decode(Answer.self, from: d).standby)
            dismiss()
        } catch { problem = (error as? APIError)?.message ?? "Can't reach procmon."; saving = false }
    }
}

#if DEBUG
#Preview("Standby") {
    let now = Date.now.timeIntervalSince1970
    let list = [Standby(from: "VSERVER", to: "birkbluff", every: 15, ready: true, copied_at: now - 400, behind: false,
                        hot: HotState(status: "on", sides: [.init(name: "VSERVER", ok: true, why: ""), .init(name: "birkbluff", ok: false, why: "the app doesn't answer")])),
                Standby(from: "VSERVER", to: "birkbluff", every: 15, ready: true, copied_at: now - 700, down_since: now - 300,
                        down_why: "VSERVER isn't checking in", behind: false),
                Standby(from: "VSERVER", to: "birkbluff", every: 15, ready: true, copied_at: now - 400, behind: false, hot: HotState(status: "off", sides: []))]
    ScrollView {
        VStack(spacing: 14) {
            ForEach([0, 2, 1], id: \.self) { i in
                StandbyCard(project: "topgun-towing", path: "x", moving: false) { _ in }
                    .card(StandbyOptions(from: "VSERVER", computers: ["birkbluff"], hub: "MacBook Pro", stays: false, standby: list[i]))
            }
            StandbyCard(project: "topgun-towing", path: "x", moving: false) { _ in }
                .card(StandbyOptions(from: "VSERVER", computers: ["birkbluff", "MacBook Air"], hub: "MacBook Pro", stays: false))
        }.padding(16)
    }.background(PM.bg).preferredColorScheme(.dark)
}
#Preview("Choose a standby") {
    StandbySheet(project: "topgun-towing", path: "x", o: StandbyOptions(from: "VSERVER", computers: ["birkbluff", "MacBook Air"], hub: "MacBook Pro",
                 stays: false, standby: Standby(from: "VSERVER", to: "birkbluff", every: 15, ready: true, behind: false))) { _ in }
}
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
