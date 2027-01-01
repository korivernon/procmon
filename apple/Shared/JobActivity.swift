// The Lock Screen card for a long job (procmon/jobs.py): a title, how many are done, how many are left.
// The server starts it by push as "JobAttributes"; the names here must match jobs.py's _state and push_once.
import Foundation
#if canImport(ActivityKit)
import ActivityKit

struct JobAttributes: ActivityAttributes {
    struct ContentState: Codable, Hashable {
        var title: String
        var done: Int
        var total: Int
        var updated: Double        // seconds since 1970: when the job last said how far it was
        var phase: String          // running, done, quiet, or renewed (taken down for a fresh card: iOS allows 8 hours)

        var left: Int { max(0, total - done) }
        var fraction: Double { total > 0 ? min(1, Double(done) / Double(total)) : 0 }
        var updatedDate: Date { Date(timeIntervalSince1970: updated) }
        var finished: Bool { phase == "done" }
        var quiet: Bool { phase == "quiet" }
        var headline: String { finished ? "Finished" : "\(left) left" }
    }
    var job: String
    var run: Int
}
#endif
