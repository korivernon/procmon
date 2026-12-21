// The bedtime nudge: every evening (10:30 PM unless changed in Settings) a reminder to start a big Claude Code job
// before bed, so the overnight hours use a window instead of leaving it empty. Local notifications only -- it works
// with procmon down. Its text is refreshed with the week's figures whenever the app opens.
import Foundation
import UserNotifications

@MainActor
final class Reminder {
    static let shared = Reminder()
    static let id = "procmon.bedtime"

    var on: Bool {
        get { UserDefaults.standard.object(forKey: "bedtimeOn") as? Bool ?? true }
        set { UserDefaults.standard.set(newValue, forKey: "bedtimeOn") }
    }
    /// minutes after midnight; 22:30 by default
    var minutes: Int {
        get { UserDefaults.standard.object(forKey: "bedtimeMinutes") as? Int ?? 22 * 60 + 30 }
        set { UserDefaults.standard.set(newValue, forKey: "bedtimeMinutes") }
    }
    var time: Date {
        get { Calendar.current.date(bySettingHour: minutes / 60, minute: minutes % 60, second: 0, of: Date()) ?? Date() }
        set {
            let c = Calendar.current.dateComponents([.hour, .minute], from: newValue)
            minutes = (c.hour ?? 22) * 60 + (c.minute ?? 30)
        }
    }

    private var body = "Start a big Claude Code run before bed, so the hours you sleep use a window."

    func ensureScheduled() async {
        let c = UNUserNotificationCenter.current()
        guard on else { c.removePendingNotificationRequests(withIdentifiers: [Self.id]); return }
        let granted = (try? await c.requestAuthorization(options: [.alert, .sound, .badge])) ?? false
        guard granted else { return }
        let n = UNMutableNotificationContent()
        n.title = "Queue tonight's big run"
        n.body = body
        n.sound = .default
        n.threadIdentifier = "bedtime"
        n.userInfo = ["open": "claude"]
        let t = UNCalendarNotificationTrigger(dateMatching: DateComponents(hour: minutes / 60, minute: minutes % 60), repeats: true)
        c.removePendingNotificationRequests(withIdentifiers: [Self.id])
        try? await c.add(UNNotificationRequest(identifier: Self.id, content: n, trigger: t))
    }

    /// The week so far and where the window stands, in tonight's reminder.
    func refreshText(_ g: Glance?) {
        guard let g else { return }
        var s = "Start a big Claude Code run before bed. This week so far: \(Fmt.money(g.week.total))"
        if g.week.prev > 0 { s += " (\(Fmt.change(g.week.change)) on last week)" }
        s += "."
        body = s
        Task { await ensureScheduled() }
    }
}
