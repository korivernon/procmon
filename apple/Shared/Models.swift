// What procmon's JSON looks like to the app. Decoded loosely: a field procmon drops or renames reads as empty rather
// than failing the whole screen.
import Foundation

/// GET /api/app/glance -- the 5-hour window, today, this week and 30 days (widgets, Live Activity, AI tab).
struct Glance: Codable, Equatable {
    struct Window: Codable, Equatable {
        var open: Bool
        var hit: Bool
        var pct: Double
        var used: Double
        var limit: Double
        var start: Double?
        var reset: Double?
        var reset_in: String
        var projected_pct: Double
        var rate_now: Double
        var line: String
        var sub: String
    }
    /// The plan's weekly limit, from Claude's own reading plus the use since. Nil until there is a reading.
    struct WeekLimit: Codable, Equatable { var pct: Double; var reset: Double?; var read_at: Double?; var sub: String }
    struct Today: Codable, Equatable { var cc: Double; var apps: Double; var total: Double }
    struct Week: Codable, Equatable { var total: Double; var prev: Double; var change: Double? }
    struct Last30: Codable, Equatable {
        var total: Double; var cc: Double; var apps: Double; var per_day: Double; var change: Double?
        var cc_responses: Int; var apps_calls: Int
    }
    struct Day: Codable, Equatable, Identifiable {
        var key: String; var label: String; var cc: Double; var apps: Double
        var id: String { key }
        var total: Double { cc + apps }
    }
    var updated: Double
    var window: Window
    var week_limit: WeekLimit?
    var today: Today
    var week: Week
    var last30: Last30
    var days: [Day]

    var resetDate: Date? { window.reset.map { Date(timeIntervalSince1970: $0) } }
    var updatedDate: Date { Date(timeIntervalSince1970: updated) }

    static let sample = Glance(
        updated: Date().timeIntervalSince1970,
        window: .init(open: true, hit: false, pct: 42, used: 44.3, limit: 105.6, start: Date().timeIntervalSince1970 - 7200,
                      reset: Date().timeIntervalSince1970 + 10800, reset_in: "3h 0m", projected_pct: 88, rate_now: 18,
                      line: "42% of the limit · $44 of ~$106", sub: "Resets 4:50pm (in 3h 0m)"),
        week_limit: .init(pct: 27, reset: Date().timeIntervalSince1970 + 400_000, read_at: Date().timeIntervalSince1970,
                          sub: "Resets Fri Jan 1, 3pm"),
        today: .init(cc: 61.2, apps: 1.4, total: 62.6),
        week: .init(total: 719, prev: 1519, change: -0.53),
        last30: .init(total: 3912, cc: 3850, apps: 62, per_day: 130, change: 0.12, cc_responses: 41000, apps_calls: 3100),
        days: (0..<7).map { i in
            .init(key: "2026-12-\(15 + i)", label: ["Tue", "Wed", "Thu", "Fri", "Sat", "Sun", "Mon"][i],
                  cc: [120, 180, 90, 210, 60, 40, 62][i], apps: [2, 3, 1, 4, 1, 1, 1.4][i])
        })
}

/// GET /api/app/weekly
struct Weekly: Codable {
    struct Day: Codable, Identifiable {
        var key: String; var label: String; var cc: Double; var apps: Double; var responses: Int; var calls: Int
        var id: String { key }
        var total: Double { cc + apps }
    }
    struct Wk: Codable, Identifiable {
        var week: String; var label: String; var cc: Double; var apps: Double; var days: Int; var total: Double
        var id: String { week }
    }
    struct Project: Codable, Identifiable {
        var name: String; var total: Double; var cc: Double; var apps: Double
        var id: String { name }
    }
    var days: [Day]
    var total: Double
    var prev: Double
    var change: Double?
    var per_day: Double
    var cc_responses: Int
    var apps_calls: Int
    var weeks: [Wk]
    var projects: [Project]
}

/// GET /api/claude/usage (the Claude pacing page)
struct ClaudeUsage: Decodable {
    struct Pace: Decodable {
        var open: Bool?
        var used: Double?
        var limit: Double?
        var elapsed_min: Double?
        var left_min: Double?
        var rate_now: Double?
        var rate_window: Double?
        var idle_min: Double?
        var sessions: Int?
        var hit: Bool?
        var room: Double?
        var need_rate: Double?
        var projected: Double?
        var projected_pct: Double?
        var hit_at: String?
        var reset: String?
        var start: String?
        var advice: [String]?
        var projects: [String: Double]?
        var models: [String: Double]?
    }
    struct Day: Decodable, Identifiable { var day: String; var used: Double; var windows: Int; var hits: Int; var id: String { day } }
    struct Model: Decodable, Identifiable { var model: String; var used: Double; var id: String { model } }
    /// ["pomtrader", 114.98] -- a project and what it spent in a window
    struct Spend: Decodable {
        var name: String
        var used: Double
        init(from d: Decoder) throws {
            var c = try d.unkeyedContainer()
            name = try c.decode(String.self)
            used = (try? c.decode(Double.self)) ?? 0
        }
    }
    struct Win: Decodable, Identifiable {
        var start: String; var end: String?; var used: Double; var responses: Int?; var sessions: Int?
        var hit: Bool?; var pct: Double?; var top: [Spend]?
        var id: String { start }
        var topLine: String { (top ?? []).prefix(2).map { "\($0.name) \(Fmt.money($0.used))" }.joined(separator: " · ") }
    }
    struct Week: Decodable { var used: Double?; var prev: Double?; var windows: Int?; var util: Double? }   // util: % already
    var pace: Pace?
    var limit: Double?
    var limit_basis: String?
    var tip: String?
    var trend: [String]?
    var days: [Day]?
    var hours: [Double]?
    var models: [Model]?
    var windows: [Win]?
    var week: Week?
}

/// GET /api/ai/overview?range=
struct AIOverview: Decodable {
    struct Totals: Decodable {
        var cc: Double; var apps: Double; var total: Double; var per_day: Double?; var days: Int?
        var change: Double?; var prev_total: Double?; var cc_responses: Int?; var apps_calls: Int?
    }
    struct Point: Decodable, Identifiable {
        var key: String; var label: String; var cc: Double; var apps: Double; var total: Double; var partial: Bool?
        var id: String { key }
    }
    struct Project: Decodable, Identifiable {
        var name: String; var cc: Double; var apps: Double; var total: Double; var cc_responses: Int?; var apps_calls: Int?
        var id: String { name }
    }
    struct Model: Decodable, Identifiable {
        var model: String; var kind: String; var cost: Double; var count: Int
        var id: String { kind + model }
    }
    var range: String
    var totals: Totals
    var series: [Point]
    var projects: [Project]
    var models: [Model]
}

/// GET /api/status -- projects and their processes
struct ProjectStatus: Decodable, Identifiable {
    struct Proc: Decodable, Identifiable {
        var id: String
        var name: String
        var status: String
        var desired_state: String?
        var run_mode: String?
        var schedule_cron: String?
        var last_exit_code: Int?
        var last_started_at: String?
        var last_stopped_at: String?
        var off_here: String?
        /// the computer it runs on instead, when procmon knows
        var runs_on: String?
        var log_bytes_24h: String?
        var awaiting_restart_confirmation: Bool?
        /// how it's set up, for Edit (from /api/status and /api/nodes)
        var command: String?
        var working_dir: String?
        var autostart: Bool?
        var live_only: Bool?
        var only_platform: String?
        var db_tables: String?
        /// only on a project's own page
        var cpu: Double?
        var memory: Double?
        /// set up to run on another computer (procmon says why in off_here)
        var elsewhere: Bool { !(off_here ?? "").isEmpty }
        /// "Runs on VSERVER", or why it's off on this one
        var place: String { (runs_on ?? "").isEmpty ? "Not on this computer: \(off_here ?? "")" : "Runs on \(runs_on!)" }
        var isDown: Bool { status == "red" && !elsewhere && desired_state != "stopped" }
    }
    var id: String
    var name: String
    /// where it runs, by name
    var computer: String?
    var public_url: String?
    var status: String
    var usage_24h: String?
    var processes: [Proc]
}

/// GET /api/nodes -- the other computers' procmons, each with its own projects
struct Machine: Decodable, Identifiable {
    var name: String
    var ok: Bool
    var error: String?
    var projects: [ProjectStatus]?
    var id: String { name }
    /// what's running there now; an offline one's last list is old, so it isn't shown as if it were current
    var current: [ProjectStatus] { ok ? projects ?? [] : [] }
}

/// GET /api/computers -- how each computer is doing (computers.py)
struct Computer: Decodable, Identifiable {
    struct System: Decodable {
        var os: String?
        var cpu: Double?
        var mem_total: Double?
        var mem_used: Double?
        var disk_total: Double?
        var disk_free: Double?
        var boot: Double?
        var battery: Int?
        var charging: Bool?
    }
    struct Issue: Decodable { var level: String; var text: String }
    var name: String
    var hub: Bool
    var online: Bool
    var error: String?
    var status: String
    var platform: String?
    var system: System?
    var issues: [Issue]
    var processes: Int
    var running: Int
    var id: String { name }
}

/// GET /api/app/process/<id> -- one process up close
struct ProcessDetail: Decodable {
    struct Part: Decodable, Identifiable { var pid: Int; var name: String; var cpu: Double; var memory: Double; var threads: Int; var id: Int { pid } }
    struct Running: Decodable { var cpu: Double; var memory: Double; var threads: Int; var ports: [Int]; var parts: [Part] }
    struct Slot: Decodable, Identifiable { var start: String; var log: Double; var db: Double; var id: String { start } }
    struct Event: Decodable, Identifiable, Equatable { var id: String; var type: String; var detail: String; var at: String?; var process: String? }
    var id: String
    var name: String
    var project: String
    var public_url: String?
    var status: String
    var desired_state: String?
    var off_here: String?
    var runs_on: String?
    var machine: String?
    var run_mode: String?
    var schedule_cron: String?
    var next_run: String?
    var autostart: Bool
    var live_only: Bool
    var gave_up: Bool
    var awaiting_restart_confirmation: Bool
    var pid: Int?
    var running: Running?
    var last_exit_code: Int?
    var last_started_at: String?
    var last_stopped_at: String?
    var command: String
    var working_dir: String?
    var env_names: [String]
    var db_tables: [String]
    var crashes: [String: Int]
    var growth: [String: [Slot]]
    var events: [Event]
    var elsewhere: Bool { !(off_here ?? "").isEmpty }
    /// the same process as the lists have it; a scheduled one counts as running only during a run
    var proc: ProjectStatus.Proc {
        .init(id: id, name: name, status: run_mode == "scheduled" || running == nil ? status : "green",
              desired_state: run_mode == "scheduled" ? (running == nil ? "stopped" : "running") : desired_state,
              run_mode: run_mode, schedule_cron: schedule_cron, last_started_at: last_started_at, off_here: off_here, runs_on: runs_on)
    }
}

/// GET /api/app/project/<id> -- a project's processes together
struct ProjectDetail: Decodable {
    var id: String
    var name: String
    var public_url: String?
    var machine: String?
    var cpu: Double
    var memory: Double
    var running: Int
    var processes: [ProjectStatus.Proc]
    var crashes: [String: Int]
    var growth: [String: [ProcessDetail.Slot]]
    var has_db: Bool
    var ai_calls: Int
    var ai_cost: Double
    var events: [ProcessDetail.Event]
}

/// GET /api/app/process/<id>/events
struct ProcessEvents: Decodable { var events: [ProcessDetail.Event]; var more: Bool }

/// GET /processes/<id>/logs
struct ProcessLog: Decodable { var log: String }

/// GET /api/usage-summary -- log and database growth per process
struct UsageRow: Decodable, Identifiable {
    struct Win: Decodable { var log_bytes: Double?; var db_bytes: Double? }
    var process_id: String
    var process_name: String
    var project_name: String
    var windows: [String: Win]
    var id: String { process_id }
    func bytes(_ w: String) -> Double { (windows[w]?.log_bytes ?? 0) + (windows[w]?.db_bytes ?? 0) }
}

/// GET /api/cloudflare/status
struct CloudflareStatus: Decodable {
    struct Host: Decodable, Identifiable { var hostname: String; var service: String?; var id: String { hostname } }
    struct Tunnel: Decodable, Identifiable {
        var id: String; var name: String; var status: String?; var hostnames: [Host]?; var source: String?
    }
    var configured: Bool?
    var valid: Bool?
    var status: String?
    var error: String?
    var expires_on: String?
    var zones: [String]?
    var tunnels: [Tunnel]?
}

enum Fmt {
    static func money(_ v: Double, cents: Bool = false) -> String {
        let f = NumberFormatter()
        f.numberStyle = .currency
        f.currencyCode = "USD"
        f.maximumFractionDigits = cents || abs(v) < 10 ? 2 : 0
        f.minimumFractionDigits = f.maximumFractionDigits == 2 ? 2 : 0
        return f.string(from: NSNumber(value: v)) ?? "$\(Int(v))"
    }
    static func minutes(_ m: Double) -> String {
        let t = Int(m.rounded())
        return t >= 60 ? "\(t / 60)h \(t % 60)m" : "\(t)m"
    }
    /// chart axes: whole dollars
    static func axis(_ v: Double) -> String { v >= 1000 ? String(format: "$%.1fk", v / 1000) : "$\(Int(v))" }
    static func pct(_ v: Double) -> String { "\(Int(v.rounded()))%" }
    static func change(_ v: Double?) -> String {
        guard let v else { return "" }
        let p = Int((v * 100).rounded())
        return p == 0 ? "flat" : (p > 0 ? "up \(p)%" : "down \(-p)%")
    }
    static func bytes(_ b: Double) -> String {
        let f = ByteCountFormatter()
        f.countStyle = .file
        return f.string(fromByteCount: Int64(b))
    }
    static func count(_ n: Int) -> String { n >= 1000 ? String(format: "%.1fk", Double(n) / 1000) : "\(n)" }
    static func time(_ d: Date) -> String { d.formatted(date: .omitted, time: .shortened) }

    /// procmon's timestamps: ISO with or without an offset (no offset = UTC)
    static func date(_ s: String?) -> Date? {
        guard let s, !s.isEmpty else { return nil }
        let f = ISO8601DateFormatter()
        for opts: ISO8601DateFormatter.Options in [[.withInternetDateTime, .withFractionalSeconds], [.withInternetDateTime]] {
            f.formatOptions = opts
            if let d = f.date(from: s) { return d }
        }
        let p = DateFormatter()
        p.locale = Locale(identifier: "en_US_POSIX")
        p.timeZone = TimeZone(identifier: "UTC")
        for fmt in ["yyyy-MM-dd'T'HH:mm:ss.SSSSSS", "yyyy-MM-dd'T'HH:mm:ss"] {
            p.dateFormat = fmt
            if let d = p.date(from: s) { return d }
        }
        return nil
    }
}

/// GET /api/ai/uses?window= -- every AI API call the apps make, by app and by use
struct AIUses: Decodable {
    struct Route: Decodable, Equatable { var provider: String?; var model: String? }
    struct Total: Decodable { var calls: Int; var cost: Double; var tokens: Int; var uses: Int; var apps: Int }
    struct ModelUse: Decodable, Identifiable {
        var provider: String; var model: String; var calls: Int; var cost: Double
        var id: String { provider + model }
    }
    struct Use: Decodable, Identifiable {
        var project_id: String; var project: String; var category: String
        var label: String?; var what: String?; var note: String?; var claude_only: String?
        var route: Route?; var project_route: Route?
        var models: [ModelUse]; var processes: [String]
        var calls: Int; var errors: Int; var blocked: Int; var unpriced: Int; var switched: Int
        var cost: Double; var tokens_in: Int; var tokens_out: Int; var p50_ms: Double?; var last_at: String?
        var id: String { project_id + "|" + category }
        var name: String { label ?? (category.isEmpty ? "Unlabeled" : category) }
    }
    struct App: Decodable, Identifiable {
        var project_id: String; var project: String; var calls: Int; var cost: Double; var tokens: Int; var uses: Int
        var route: Route?; var claude_only: String?; var needs_restart: [String]
        var id: String { project_id }
    }
    var window: String
    var total: Total
    var uses: [Use]
    var projects: [App]
}

/// GET /api/ai/uses/calls
struct AICalls: Decodable {
    struct Call: Decodable {
        var created_at: String; var provider: String?; var model: String?; var requested_model: String?; var status: String
        var input_tokens: Int; var output_tokens: Int; var cache_read_tokens: Int; var cache_write_tokens: Int
        var cost: Double?; var latency_ms: Double?
    }
    var calls: [Call]
}

/// GET /api/ai/models -- one provider's models to switch to
struct AIProvider: Decodable { var label: String; var models: [String]; var note: String? }

/// GET /api/ai/billed -- the providers' own usage reports against what procmon recorded
struct AIBilled: Decodable {
    struct BilledKey: Decodable {
        var key_id: String?; var name: String?; var hint: String?; var requests: Int?; var recorded_calls: Int
        var billed_cost: Double?; var recorded_cost: Double; var unaccounted_cost: Double?; var unaccounted_tokens: Int
        var is_procmon: Bool?; var models: [String]
    }
    struct Win: Decodable {
        var keys: [BilledKey]; var billed_cost: Double?; var recorded_cost: Double
        var unaccounted_cost: Double?; var unaccounted_tokens: Int
    }
    struct Hour: Decodable { var start: String; var unaccounted_tokens: Int }
    struct Provider: Decodable {
        var windows: [String: Win]; var hourly: [Hour]; var cost_note: String?; var drip_hours: Int; var hours: Int
    }
    var configured: [String: Bool]
    var key_source: [String: String?]?          // "entered" here or on the web, "env", or none
    var providers: [String: Provider]
    var errors: [String: String]
}

extension Fmt {
    /// API spend: small amounts keep their digits, nothing known reads as a dash
    static func spend(_ v: Double?) -> String {
        guard let v else { return "—" }
        if v == 0 { return "$0" }
        return v < 0.001 ? "<$0.001" : v < 1 ? String(format: "$%.3f", v) : money(v, cents: v < 100)
    }
    static func tokens(_ n: Int) -> String { n >= 1_000_000 ? String(format: "%.1fM", Double(n) / 1_000_000) : count(n) }
    static func ms(_ v: Double?) -> String {
        guard let v else { return "—" }
        return v >= 60_000 ? String(format: "%.1f min", v / 60_000) : v >= 1000 ? String(format: "%.1f s", v / 1000) : "\(Int(v)) ms"
    }
    /// a share of the whole: tiny ones don't read as nothing
    static func share(_ v: Double?) -> String {
        guard let v else { return "—" }
        return v == 0 ? "0%" : v < 0.1 ? "<0.1%" : v < 10 ? String(format: "%.1f%%", v) : pct(v)
    }
    static func provider(_ p: String) -> String { ["anthropic": "Claude", "openai": "OpenAI", "ahia": "ahïa"][p] ?? p }
}

/// GET /api/ai/tripwire -- the daily AI spending limit, and the trip that turned AI off
struct AILimit: Decodable {
    struct Use: Decodable { var app: String; var use: String; var calls: Int; var cost: Double }
    struct Today: Decodable { var spent: Double; var unseen: Double; var top: [Use] }
    struct Trip: Decodable {
        struct Detail: Decodable { var top: [Use]?; var ended: [String]? }
        var tripped_at: String; var spent: Double; var allowance: Double; var detail: Detail
    }
    var tripped: Bool
    var trip: Trip?
    var limit: Double
    var allowance: Double
    var today: Today
}

/// GET /api/ai/log -- every AI call in a window: when, what for, where from, its cost and its share of the whole
struct AILog: Decodable {
    struct Total: Decodable { var calls: Int; var cost: Double; var unpriced: Int }
    struct App: Decodable, Identifiable {
        var project_id: String; var app: String; var calls: Int; var cost: Double; var share: Double?
        var id: String { project_id }
    }
    struct Slot: Decodable, Identifiable, Equatable {
        var start: Double; var end: Double; var cost: Double; var calls: Int; var apps: [String: Double]
        var id: Double { start }
        var date: Date { Date(timeIntervalSince1970: start) }
    }
    struct Matched: Decodable { var calls: Int; var cost: Double; var share: Double? }
    struct Call: Decodable, Identifiable {
        var id: String; var at: String; var project_id: String; var app: String; var use: String; var what: String?
        var `where`: String; var by_hand: Bool; var key: String?; var model: String?; var asked: String?; var status: String
        var tokens_in: Int; var cached: Int; var tokens_out: Int; var web_searches: Int; var ms: Double?
        var cost: Double?; var share: Double?
    }
    var window: String; var asof: Double; var hourly: Bool
    var total: Total; var by_app: [App]; var slots: [Slot]; var matched: Matched
    var calls: [Call]; var more: Bool
}
