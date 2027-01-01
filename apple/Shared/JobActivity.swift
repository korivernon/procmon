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

        var now: String?           // what it's doing at the moment
        var eta: Double?           // when it should finish, seconds since 1970; 0 while it can't be told

        var left: Int { max(0, total - done) }
        var fraction: Double { total > 0 ? min(1, Double(done) / Double(total)) : 0 }
        var updatedDate: Date { Date(timeIntervalSince1970: updated) }
        var finished: Bool { phase == "done" }
        var quiet: Bool { phase == "quiet" }
        var doing: String? { phase == "running" && now?.isEmpty == false ? now : nil }
        /// "Done around 4:35 PM", to the nearest 5 minutes; with the day when it isn't today.
        var finish: String? {
            guard phase == "running", let eta, eta > updated else { return nil }
            let d = Date(timeIntervalSince1970: (eta / 300).rounded() * 300)
            let sameDay = Calendar.current.isDate(d, inSameDayAs: updatedDate)
            return "Done around " + (sameDay ? d.formatted(date: .omitted, time: .shortened)
                                             : d.formatted(.dateTime.weekday(.abbreviated).hour().minute()))
        }
        var headline: String { finished ? "Finished" : "\(left) left" }
    }
    var job: String
    var run: Int
}
#endif
