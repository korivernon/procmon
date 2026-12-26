// AI API -- the web page's Usage › AI API on the phone (asked 12/26: "where's the api section"): what the apps spent
// calling AI, by app and by use, what each call is for, switching the model a use gets, and what the providers billed
// to the keys against what procmon recorded.
import SwiftUI

let apiWindows = [("24h", "24h", "the last 24 hours"), ("7d", "7d", "the last 7 days"), ("30d", "30d", "the last 30 days"),
                  ("mtd", "Month", "this month"), ("last_month", "Last mo.", "last month")]

struct APISection: View {
    @Binding var window: String
    var uses: AIUses?
    var billed: AIBilled?
    var billedError: String?
    var error: String?
    var reload: () async -> Void

    var body: some View {
        Picker("Window", selection: $window) {
            ForEach(apiWindows, id: \.0) { Text($0.1).tag($0.0) }
        }.pickerStyle(.segmented)
        if let uses {
            let when = apiWindows.first { $0.0 == uses.window }?.2 ?? ""
            Card(title: "Recorded by procmon") {
                Text(Fmt.spend(uses.total.cost)).font(.system(size: 34, weight: .bold, design: .rounded))
                    .foregroundStyle(PM.text).monospacedDigit()
                Text("recorded from your apps' AI calls in \(when)").font(.subheadline).foregroundStyle(PM.muted)
                HStack {
                    Stat(value: Fmt.count(uses.total.calls), label: "Calls")
                    Stat(value: Fmt.tokens(uses.total.tokens), label: "Tokens")
                    Stat(value: "\(uses.total.apps)", label: "Apps")
                }
                Text("Counts your apps and the Python scripts run on this Mac. Scripts run by hand before December 26 are missing, so your bill can be higher. The full amount is under Billed to your keys.")
                    .font(.caption).foregroundStyle(PM.faint)
            }
            NavigationLink { CallLogView(window: uses.window) } label: {
                Card {
                    HStack {
                        VStack(alignment: .leading, spacing: 3) {
                            Text("Call log").font(.headline).foregroundStyle(PM.text)
                            Text("Every call: when, what for, where from, its cost and its share of the total").font(.caption)
                                .foregroundStyle(PM.muted).multilineTextAlignment(.leading)
                        }
                        Spacer()
                        Image(systemName: "chevron.right").font(.caption.weight(.bold)).foregroundStyle(PM.faint)
                    }
                }
            }.buttonStyle(.plain)
            if let error { Text(error).font(.caption).foregroundStyle(PM.amber) }
            BilledCards(billed: billed, window: uses.window, error: billedError, reload: reload)
            let peak = uses.projects.map(\.cost).max() ?? 0
            ForEach(uses.projects) { app in
                APIAppCard(app: app, uses: uses.uses.filter { $0.project_id == app.project_id }, window: uses.window, peak: peak,
                           reload: reload)
            }
            if uses.projects.isEmpty { Text("No AI calls recorded yet.").foregroundStyle(PM.muted).padding(.top, 30) }
        } else {
            Placeholder(error: error) { await reload() }
        }
    }
}

/// Pasting a provider's admin key (asked 12/26). It goes straight to procmon, which checks and keeps it; the phone doesn't.
private struct AdminKeyEntry: View {
    var provider: String
    var reload: () async -> Void
    @State private var key = ""
    @State private var working = false
    @State private var error: String?

    private var page: (name: String, url: URL) {
        provider == "openai"
            ? ("OpenAI platform › Organization › Admin keys", URL(string: "https://platform.openai.com/settings/organization/admin-keys")!)
            : ("Claude Console › Settings › Admin keys", URL(string: "https://platform.claude.com/settings/admin-keys")!)
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Divider().overlay(PM.card2)
            Text("\(Fmt.provider(provider)) admin key").font(.subheadline.weight(.medium)).foregroundStyle(PM.text)
            Link(page.name, destination: page.url).font(.caption)
            HStack {
                SecureField("", text: $key, prompt: Text(provider == "openai" ? "sk-admin-…" : "sk-ant-admin01-…").foregroundStyle(PM.faint))
                    .foregroundStyle(PM.text)
                    .textContentType(.none).textInputAutocapitalization(.never).autocorrectionDisabled()
                    .submitLabel(.done).onSubmit(save)
                    .padding(10).background(PM.card2, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
                    .accessibilityLabel("\(Fmt.provider(provider)) admin key")
                Button(working ? "Checking…" : "Save", action: save).buttonStyle(.borderedProminent).disabled(working || key.isEmpty)
            }
            if let error { Text(error).font(.caption).foregroundStyle(PM.red) }
        }
    }

    private func save() {
        guard !working, !key.isEmpty else { return }
        working = true
        error = nil
        Task {
            defer { working = false }
            do {
                _ = try await API.request("/api/ai/admin-key", method: "POST", body: ["provider": provider, "key": key], timeout: 45)
                key = ""
                await reload()
            } catch { self.error = (error as? APIError)?.message ?? "Couldn't reach procmon, so the key isn't saved." }
        }
    }
}

private struct AdminKeyRemove: View {
    var provider: String
    var reload: () async -> Void
    @State private var asking = false
    @State private var error: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            Button("Remove \(Fmt.provider(provider)) admin key") { asking = true }.font(.caption)
                .confirmationDialog("Remove the \(Fmt.provider(provider)) admin key?", isPresented: $asking, titleVisibility: .visible) {
                    Button("Remove", role: .destructive) {
                        Task {
                            do { _ = try await API.request("/api/ai/admin-key", method: "DELETE", body: ["provider": provider]); await reload() }
                            catch { self.error = (error as? APIError)?.message ?? "Couldn't remove it." }
                        }
                    }
                } message: { Text("The key stays active until you delete it at \(Fmt.provider(provider)).") }
            if let error { Text(error).font(.caption).foregroundStyle(PM.red) }
        }.frame(maxWidth: .infinity, alignment: .leading)
    }
}

private struct BilledCards: View {
    var billed: AIBilled?
    var window: String
    var error: String?
    var reload: () async -> Void

    var body: some View {
        if let b = billed {
            ForEach(b.providers.keys.sorted(), id: \.self) { p in
                if let d = b.providers[p], let w = d.windows[window] { card(p, d, w) }
            }
            ForEach(b.errors.keys.sorted(), id: \.self) { p in
                Text("\(Fmt.provider(p)): couldn't read the usage report. \(b.errors[p] ?? "")").font(.caption).foregroundStyle(PM.amber)
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
            let missing = b.configured.filter { !$0.value }.keys.sorted()
            if !missing.isEmpty {
                Card(title: "Billed to your keys") {
                    Text("Not connected for \(missing.map(Fmt.provider).joined(separator: " or "))")
                        .font(.headline).foregroundStyle(PM.text)
                    Text("An admin key lets procmon read the full amount from each provider's own report, including calls it didn't record.")
                        .font(.caption).foregroundStyle(PM.muted)
                    ForEach(missing, id: \.self) { AdminKeyEntry(provider: $0, reload: reload) }
                    Text("procmon checks the key with the provider, then keeps it on your Mac only. It isn't shown again.")
                        .font(.caption).foregroundStyle(PM.faint)
                }
            }
            ForEach(b.configured.keys.sorted().filter { (b.key_source?[$0] ?? nil) == "entered" }, id: \.self) {
                AdminKeyRemove(provider: $0, reload: reload)
            }
        } else if let error {
            Text("Couldn't load what's billed to your keys. \(error)").font(.caption).foregroundStyle(PM.amber)
                .frame(maxWidth: .infinity, alignment: .leading)
        }
    }

    private func card(_ p: String, _ d: AIBilled.Provider, _ w: AIBilled.Win) -> some View {
        let leak = (w.unaccounted_cost ?? 0) > 0.005 || w.unaccounted_tokens > 0
        let hours = Array(d.hourly.suffix(48))
        let peak = max(hours.map(\.unaccounted_tokens).max() ?? 1, 1)
        return Card(title: "Billed to your \(Fmt.provider(p)) keys") {
            Text(Fmt.spend(w.billed_cost)).font(.system(size: 30, weight: .bold, design: .rounded)).foregroundStyle(PM.text)
                .monospacedDigit()
            HStack {
                Stat(value: Fmt.spend(w.recorded_cost), label: "Recorded")
                Stat(value: Fmt.spend(w.unaccounted_cost), label: "Not recorded", tint: leak ? PM.red : PM.text)
            }
            HStack {
                Stat(value: Fmt.spend(d.windows["mtd"]?.billed_cost), label: "This month")
                Stat(value: Fmt.spend(d.windows["last_month"]?.billed_cost), label: "Last month")
            }
            if !hours.isEmpty {
                HStack(alignment: .bottom, spacing: 2) {
                    ForEach(Array(hours.enumerated()), id: \.offset) { _, h in
                        Capsule().fill(h.unaccounted_tokens > 0 ? PM.red : PM.card2)
                            .frame(maxWidth: .infinity)
                            .frame(height: max(3, 36 * CGFloat(h.unaccounted_tokens) / CGFloat(peak)))
                    }
                }.frame(height: 36, alignment: .bottom).accessibilityHidden(true)
                Text("\(d.drip_hours) of the last \(d.hours) hours had usage procmon didn't record.")
                    .font(.caption).foregroundStyle(PM.muted)
            }
            ForEach(Array(w.keys.enumerated()), id: \.offset) { _, k in
                Divider().overlay(PM.card2)
                HStack(alignment: .top) {
                    VStack(alignment: .leading, spacing: 2) {
                        Text(k.name ?? k.key_id ?? "No key").font(.subheadline.weight(.medium)).foregroundStyle(PM.text)
                        Text(([k.hint] + k.models.prefix(2).map(Optional.some)).compactMap { $0 }.joined(separator: " · "))
                            .font(.caption).foregroundStyle(PM.faint)
                    }
                    Spacer()
                    VStack(alignment: .trailing, spacing: 2) {
                        Text(Fmt.spend(k.billed_cost)).font(.subheadline).foregroundStyle(PM.text).monospacedDigit()
                        if k.unaccounted_tokens > 0 {
                            Text(k.unaccounted_cost.map { Fmt.spend($0) + " not recorded" } ?? "\(Fmt.tokens(k.unaccounted_tokens)) tokens not recorded")
                                .font(.caption).foregroundStyle(PM.red)
                        }
                    }
                }
            }
            Text("From \(Fmt.provider(p))'s own report, which runs up to a day behind.").font(.caption).foregroundStyle(PM.faint)
        }
    }
}

private struct APIAppCard: View {
    var app: AIUses.App
    var uses: [AIUses.Use]
    var window: String
    var peak: Double
    var reload: () async -> Void
    @State private var open = false

    var body: some View {
        Card {
            Button { withAnimation(.snappy) { open.toggle() } } label: {
                VStack(alignment: .leading, spacing: 8) {
                    HStack(spacing: 10) {
                        VStack(alignment: .leading, spacing: 2) {
                            Text(app.project).font(.headline).foregroundStyle(PM.text)
                            Text("\(app.uses) use\(app.uses == 1 ? "" : "s") · \(Fmt.count(app.calls)) call\(app.calls == 1 ? "" : "s")")
                                .font(.caption).foregroundStyle(PM.muted)
                        }
                        Spacer()
                        Text(Fmt.spend(app.cost)).font(.headline).foregroundStyle(PM.text).monospacedDigit()
                        Image(systemName: "chevron.down").font(.caption.weight(.bold)).foregroundStyle(PM.faint)
                            .rotationEffect(.degrees(open ? 180 : 0))
                    }
                    GeometryReader { geo in
                        Capsule().fill(PM.apps).frame(width: app.cost > 0 ? max(geo.size.width * app.cost / max(peak, 0.0001), 3) : 0)
                    }.frame(height: 4)
                }.contentShape(Rectangle())
            }.buttonStyle(.plain)
            if open {
                ForEach(uses) { u in
                    NavigationLink { APIUseView(use: u, window: window, changed: reload) } label: { APIUseRow(use: u) }.buttonStyle(.plain)
                }
                NavigationLink {
                    ScrollView {
                        VStack(spacing: 12) {
                            SwitchCard(projectID: app.project_id, category: "", route: app.route, claudeOnly: app.claude_only,
                                       needsRestart: app.needs_restart, changed: reload)
                        }.padding(16).frame(maxWidth: 720).frame(maxWidth: .infinity)
                    }
                    .background(PM.bg).navigationTitle(app.project)
                } label: {
                    Label(app.route?.provider.map { "Whole app uses \(Fmt.provider($0)) · \(app.route?.model ?? "")" } ?? "Switch the whole app's model",
                          systemImage: "arrow.triangle.swap").font(.caption.weight(.semibold)).foregroundStyle(PM.accent)
                }
            }
        }
    }
}

private struct APIUseRow: View {
    var use: AIUses.Use
    var body: some View {
        HStack(alignment: .top, spacing: 10) {
            VStack(alignment: .leading, spacing: 3) {
                Text(use.name).font(.subheadline.weight(.medium)).foregroundStyle(PM.text)
                if let w = use.what { Text(w).font(.caption).foregroundStyle(PM.muted).lineLimit(2) }
                if let m = use.models.first {
                    Text(m.model + (use.models.count > 1 ? " +\(use.models.count - 1)" : "")).font(.caption2).foregroundStyle(PM.faint)
                }
                if let r = use.route, let p = r.provider {
                    Text("Switched to \(Fmt.provider(p)) · \(r.model ?? "")").font(.caption2.weight(.semibold)).foregroundStyle(PM.accent)
                }
                if use.errors > 0 { Text("\(use.errors) error\(use.errors == 1 ? "" : "s")").font(.caption2).foregroundStyle(PM.red) }
            }
            Spacer()
            VStack(alignment: .trailing, spacing: 2) {
                Text(Fmt.spend(use.cost)).font(.subheadline).foregroundStyle(PM.text).monospacedDigit()
                Text("\(Fmt.count(use.calls)) call\(use.calls == 1 ? "" : "s")").font(.caption).foregroundStyle(PM.faint)
            }
            Image(systemName: "chevron.right").font(.caption2.weight(.bold)).foregroundStyle(PM.faint).padding(.top, 4)
        }
        .padding(.vertical, 3).contentShape(Rectangle())
    }
}

/// One use: what it's for, its numbers, the model it gets, and its latest calls.
struct APIUseView: View {
    var use: AIUses.Use
    var window: String
    var changed: () async -> Void
    @State private var calls: [AICalls.Call]?
    @State private var callsError: String?
    @State private var note = ""
    @State private var savedNote = ""
    @State private var noteError: String?
    @State private var saving = false

    var body: some View {
        ScrollView {
            VStack(spacing: 12) {
                Card(title: "What it's for") {
                    if let w = use.what, savedNote.isEmpty { Text(w).font(.subheadline).foregroundStyle(PM.text) }
                    TextField("Describe it in your own words", text: $note, axis: .vertical).font(.subheadline)
                        .padding(10).background(PM.sunken, in: RoundedRectangle(cornerRadius: 10))
                    if note != savedNote {
                        Button(saving ? "Saving…" : "Save description") { Task { await saveNote() } }.buttonStyle(.bordered).disabled(saving)
                    }
                    if let noteError { Text(noteError).font(.caption).foregroundStyle(PM.red) }
                }
                Card(title: "Numbers", trailing: apiWindows.first { $0.0 == window }?.2) {
                    HStack { Stat(value: Fmt.spend(use.cost), label: "Cost"); Stat(value: Fmt.count(use.calls), label: "Calls")
                        Stat(value: use.calls > 0 ? Fmt.spend(use.cost / Double(use.calls)) : "—", label: "Per call") }
                    HStack { Stat(value: Fmt.tokens(use.tokens_in), label: "Tokens in"); Stat(value: Fmt.tokens(use.tokens_out), label: "Tokens out")
                        Stat(value: Fmt.ms(use.p50_ms), label: "Median time") }
                    HStack { Stat(value: "\(use.errors)", label: "Errors", tint: use.errors > 0 ? PM.red : PM.text)
                        Stat(value: "\(use.blocked)", label: "Blocked"); Stat(value: "\(use.switched)", label: "Switched") }
                    if use.unpriced > 0 {
                        Text("\(use.unpriced) calls have no known price, so the cost is low by that much.").font(.caption).foregroundStyle(PM.amber)
                    }
                    ForEach(use.models) { m in
                        HStack {
                            Text(m.model).font(.caption).foregroundStyle(PM.muted)
                            Spacer()
                            Text("\(Fmt.count(m.calls)) · \(Fmt.spend(m.cost))").font(.caption).foregroundStyle(PM.muted).monospacedDigit()
                        }
                    }
                }
                SwitchCard(projectID: use.project_id, category: use.category, route: use.route, claudeOnly: use.claude_only, changed: changed)
                Card(title: "Recent calls") {
                    if let calls {
                        if calls.isEmpty { Text("No calls yet.").font(.subheadline).foregroundStyle(PM.muted) }
                        ForEach(Array(calls.enumerated()), id: \.offset) { _, c in
                            HStack(alignment: .top) {
                                VStack(alignment: .leading, spacing: 2) {
                                    Text(Fmt.date(c.created_at)?.formatted(date: .abbreviated, time: .shortened) ?? c.created_at)
                                        .font(.caption.weight(.medium)).foregroundStyle(PM.text)
                                    Text(c.model ?? "Unknown model").font(.caption2).foregroundStyle(PM.faint)
                                }
                                Spacer()
                                VStack(alignment: .trailing, spacing: 2) {
                                    Text(c.status == "ok" ? (c.provider == "ahia" ? "$0" : Fmt.spend(c.cost)) : c.status.capitalized)
                                        .font(.caption).monospacedDigit().foregroundStyle(c.status == "ok" ? PM.text : c.status == "error" ? PM.red : PM.amber)
                                    Text("\(Fmt.tokens(c.input_tokens + c.cache_read_tokens + c.cache_write_tokens)) in · \(Fmt.tokens(c.output_tokens)) out · \(Fmt.ms(c.latency_ms))")
                                        .font(.caption2).foregroundStyle(PM.faint)
                                }
                            }
                        }
                    } else if let callsError { Text(callsError).font(.caption).foregroundStyle(PM.amber) } else { ProgressView().tint(PM.muted) }
                }
            }
            .padding(.horizontal, 16).padding(.vertical, 12).frame(maxWidth: 720).frame(maxWidth: .infinity)
        }
        .background(PM.bg).navigationTitle(use.name).navigationBarTitleDisplayMode(.inline)
        .task {
            if calls == nil { savedNote = use.note ?? ""; note = savedNote }
            await loadCalls()
        }
        .refreshable { await loadCalls() }
    }

    private func loadCalls() async {
        var q = URLComponents()
        q.queryItems = [.init(name: "project_id", value: use.project_id), .init(name: "category", value: use.category)]
        do {
            let r: AICalls = try await API.get("/api/ai/uses/calls?" + (q.percentEncodedQuery ?? "").replacingOccurrences(of: "+", with: "%2B"))
            calls = r.calls
            callsError = nil
        } catch { if calls == nil { callsError = (error as? APIError)?.message ?? "Couldn't load the calls." } }
    }

    private func saveNote() async {
        saving = true
        defer { saving = false }
        do {
            _ = try await API.request("/api/ai/uses/note", method: "POST",
                                      body: ["project_id": use.project_id, "category": use.category, "note": note])
            savedNote = note
            noteError = nil
            await changed()
        } catch { noteError = (error as? APIError)?.message ?? "Couldn't save it." }
    }
}

/// Which model a use (or a whole app) gets: what the app asks for, or one picked here. The server refuses to move
/// anything that can lead to an order off Claude, and only Claude is offered there.
struct SwitchCard: View {
    var projectID: String
    var category: String
    var route: AIUses.Route?
    var claudeOnly: String?
    var needsRestart: [String] = []
    var changed: () async -> Void
    @State private var catalog: [String: AIProvider]?
    @State private var provider = ""
    @State private var modelName = ""
    @State private var saved: AIUses.Route?
    @State private var started = false
    @State private var saving = false
    @State private var message: String?
    @State private var failed = false

    private var choices: [String] { claudeOnly == nil ? ["anthropic", "openai", "ahia"] : ["anthropic"] }
    private var models: [String] {
        let m = catalog?[provider]?.models ?? []
        return modelName.isEmpty || m.contains(modelName) ? m : [modelName] + m
    }
    private var dirty: Bool { provider != (saved?.provider ?? "") || (!provider.isEmpty && modelName != (saved?.model ?? "")) }

    var body: some View {
        Card(title: category.isEmpty ? "Model for every use" : "Model") {
            HStack {
                Text("Use").font(.subheadline).foregroundStyle(PM.muted)
                Spacer()
                Picker("Use", selection: $provider) {
                    Text(category.isEmpty ? "Each use's own" : "What the app asks for").tag("")
                    ForEach(choices, id: \.self) { Text(Fmt.provider($0)).tag($0) }
                }
            }
            if !provider.isEmpty {
                if models.isEmpty {
                    Text(catalog == nil ? "Loading models…" : "No models available.").font(.caption).foregroundStyle(PM.muted)
                } else {
                    HStack {
                        Text("Model").font(.subheadline).foregroundStyle(PM.muted)
                        Spacer()
                        Picker("Model", selection: $modelName) {
                            if modelName.isEmpty { Text("Pick one").tag("") }
                            ForEach(models, id: \.self) { Text($0).tag($0) }
                        }
                    }
                }
                if let n = catalog?[provider]?.note { Text(n).font(.caption).foregroundStyle(PM.amber) }
            }
            if let claudeOnly { Text("Stays on Claude: \(claudeOnly). A different Claude model is fine.").font(.caption).foregroundStyle(PM.muted) }
            if !needsRestart.isEmpty {
                Text("Reaches \(needsRestart.joined(separator: ", ")) after a restart.").font(.caption).foregroundStyle(PM.amber)
            }
            if dirty {
                Button(saving ? "Saving…" : "Save") { Task { await save() } }.buttonStyle(.borderedProminent)
                    .disabled(saving || (!provider.isEmpty && modelName.isEmpty))
            }
            if let message { Text(message).font(.caption).foregroundStyle(failed ? PM.red : PM.green) }
        }
        .onChange(of: provider) { _, p in
            modelName = p == (saved?.provider ?? "") ? (saved?.model ?? "") : ""
            message = nil
        }
        .task {
            if !started { started = true; saved = route; provider = route?.provider ?? ""; modelName = route?.model ?? "" }
            if catalog == nil {
                do { catalog = try await API.get("/api/ai/models", timeout: 30) }
                catch { failed = true; message = "Couldn't load the models. \((error as? APIError)?.message ?? "")" }
            }
        }
    }

    private func save() async {
        saving = true
        defer { saving = false }
        let p = provider, m = modelName
        do {
            _ = try await API.request("/api/ai/uses/route", method: "POST",
                                      body: ["project_id": projectID, "category": category,
                                             "provider": p.isEmpty ? NSNull() : p, "model": p.isEmpty ? NSNull() : m])
            saved = p.isEmpty ? nil : .init(provider: p, model: m)
            failed = false
            message = p.isEmpty ? "Back to what the app asks for." : "Switched to \(Fmt.provider(p)) · \(m). Apps pick it up within 15 seconds."
            await changed()
        } catch {
            failed = true
            message = (error as? APIError)?.message ?? "Couldn't switch."
        }
    }
}

/// The daily AI spending limit: today against it, or, once passed, what spent it and the way to turn AI back on.
struct LimitCard: View {
    var onlyTripped = false
    @EnvironmentObject var model: AppModel
    @Environment(\.scenePhase) private var phase
    @State private var state: AILimit?
    @State private var asking = false
    @State private var working = false
    @State private var error: String?
    @State private var editing = false
    @State private var entry = ""
    @State private var below: Double?          // a new limit today's spending has already passed, waiting for a yes

    var body: some View {
        VStack(spacing: 0) {
            if let s = state {
                if let t = s.trip { tripped(t, s) } else if !onlyTripped { room(s) }
            } else if let error, !onlyTripped { Text(error).font(.caption).foregroundStyle(PM.amber) }
        }
        .alert("Daily AI limit", isPresented: $editing) {
            TextField("Dollars", text: $entry).keyboardType(.decimalPad)
            Button("Save") { save() }
            Button("Cancel", role: .cancel) {}
        } message: { Text("Dollars a day, from $1 to $500, across all your apps.") }
        .alert("This turns AI off now", isPresented: Binding(get: { below != nil }, set: { if !$0 { below = nil } }), presenting: below) { v in
            Button("Save and turn AI off", role: .destructive) { Task { await send(v) } }
            Button("Cancel", role: .cancel) {}
        } message: { v in Text("Today has already cost \(Fmt.money(state?.today.spent ?? 0, cents: true)), over a \(Fmt.money(v, cents: true)) limit.") }
        .task(id: "\(phase)\(model.glance?.updated ?? 0)") {
            guard phase == .active else { return }
            while !Task.isCancelled {
                await load()
                try? await Task.sleep(for: .seconds(30))
            }
        }
    }

    private func room(_ s: AILimit) -> some View {
        Card(title: "Today's limit") {
            HStack(alignment: .firstTextBaseline) {
                Text(Fmt.money(s.today.spent, cents: true)).font(.title2.weight(.bold)).foregroundStyle(PM.text).monospacedDigit()
                Text("of \(Fmt.money(s.allowance, cents: true))").font(.subheadline).foregroundStyle(PM.muted)
            }
            GeometryReader { geo in
                let part = min(s.today.spent / max(s.allowance, 0.01), 1)
                Capsule().fill(PM.card2).overlay(alignment: .leading) {
                    Capsule().fill(PM.level(part * 100)).frame(width: max(geo.size.width * part, 3))
                }
            }.frame(height: 6)
            Text("Past this, procmon stops all AI API calls and texts you.").font(.caption).foregroundStyle(PM.faint)
            changeButton(s)
            if let error { Text(error).font(.caption).foregroundStyle(PM.red) }
        }
    }

    private func tripped(_ t: AILimit.Trip, _ s: AILimit) -> some View {
        Card {
            Label("AI is off: daily limit passed", systemImage: "exclamationmark.octagon.fill").font(.headline).foregroundStyle(PM.red)
            Text("\(Fmt.money(t.spent, cents: true)) spent by \(Fmt.date(t.tripped_at)?.formatted(date: .abbreviated, time: .shortened) ?? "then"). The limit was \(Fmt.money(t.allowance, cents: true)). Your apps are running without AI.")
                .font(.subheadline).foregroundStyle(PM.text)
            ForEach(Array((t.detail.top ?? []).prefix(4).enumerated()), id: \.offset) { _, u in
                HStack {
                    Text("\(u.app) · \(u.use)").font(.caption).foregroundStyle(PM.muted).lineLimit(1)
                    Spacer()
                    Text(Fmt.money(u.cost, cents: true)).font(.caption).foregroundStyle(PM.text).monospacedDigit()
                }
            }
            if let e = t.detail.ended, !e.isEmpty {
                Text("Scripts ended: \(e.joined(separator: ", "))").font(.caption).foregroundStyle(PM.muted)
            }
            Button(working ? "Turning on…" : "Turn AI back on") { asking = true }.buttonStyle(.borderedProminent).disabled(working)
                .confirmationDialog("Turn AI back on?", isPresented: $asking, titleVisibility: .visible) {
                    Button("Turn AI back on") { Task { await resume() } }
                } message: { Text("Every app can call AI again, up to another \(Fmt.money(s.limit, cents: true)) today.") }
            changeButton(s)
            if let error { Text(error).font(.caption).foregroundStyle(PM.red) }
        }
        .overlay(RoundedRectangle(cornerRadius: 18, style: .continuous).stroke(PM.red.opacity(0.6)))
    }

    private func changeButton(_ s: AILimit) -> some View {
        Button("Change limit (\(Fmt.money(s.limit, cents: true)) a day)") {
            entry = s.limit.formatted(.number.precision(.fractionLength(0...2)).grouping(.never))
            error = nil
            editing = true
        }
        .font(.subheadline)
    }

    private func save() {
        guard let s = state else { return }
        guard let v = try? Double(entry.trimmingCharacters(in: .whitespaces), format: .number), (1...500).contains(v) else {
            error = "Enter an amount from $1 to $500."
            return
        }
        if !s.tripped, s.today.spent >= s.allowance - s.limit + v { below = v } else { Task { await send(v) } }
    }

    private func send(_ v: Double) async {
        do {
            state = try JSONDecoder().decode(AILimit.self, from: try await API.request("/api/ai/tripwire/limit", method: "POST", body: ["limit": v]))
            error = nil
        } catch { self.error = (error as? APIError)?.message ?? "Couldn't save the limit." }
    }

    private func load() async {
        do { state = try await API.get("/api/ai/tripwire"); error = nil }
        catch { if !Task.isCancelled, state == nil { self.error = "Couldn't load today's limit. " + ((error as? APIError)?.message ?? "") } }
    }

    private func resume() async {
        working = true
        defer { working = false }
        do {
            state = try JSONDecoder().decode(AILimit.self, from: try await API.request("/api/ai/tripwire/resume", method: "POST"))
            error = nil
        } catch { self.error = (error as? APIError)?.message ?? "Couldn't turn it back on." }
    }
}

#Preview("Billed to your keys, not connected") {
    ScrollView {
        BilledCards(billed: AIBilled(configured: ["anthropic": false, "openai": false], key_source: nil, providers: [:], errors: [:]),
                    window: "7d", error: nil) {}
        AdminKeyRemove(provider: "anthropic") {}
    }.padding().background(PM.bg).preferredColorScheme(.dark)
}
