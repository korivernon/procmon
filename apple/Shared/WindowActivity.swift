// The Live Activity: the Claude Code 5-hour window -- % of the limit, $ used, when it resets, where the pace lands.
// procmon pushes a new ContentState every few minutes (native.py content_state); the keys must match it.
import Foundation
#if canImport(ActivityKit)
import ActivityKit

struct WindowAttributes: ActivityAttributes {
    struct ContentState: Codable, Hashable {
        var pct: Double
        var used: Double
        var limit: Double
        var reset: Double          // seconds since 1970
        var projected: Double
        var today: Double
        var hit: Bool
        var updated: Double

        var resetDate: Date { Date(timeIntervalSince1970: reset) }
        var updatedDate: Date { Date(timeIntervalSince1970: updated) }

        init(pct: Double, used: Double, limit: Double, reset: Double, projected: Double, today: Double, hit: Bool, updated: Double) {
            self.pct = pct; self.used = used; self.limit = limit; self.reset = reset
            self.projected = projected; self.today = today; self.hit = hit; self.updated = updated
        }

        init(_ g: Glance) {
            self.init(pct: g.window.pct, used: g.window.used, limit: g.window.limit, reset: g.window.reset ?? 0,
                      projected: g.window.projected_pct, today: g.today.total, hit: g.window.hit, updated: g.updated)
        }
    }
    var windowStart: Double
}
#endif
