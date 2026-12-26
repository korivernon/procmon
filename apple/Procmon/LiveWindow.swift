// The Live Activity for the current 5-hour window, off unless turned on in Settings (12/26: "I don't need a live activity
// showing all the time here"): started when a window is open, updated from the app while it runs
// and by procmon's pushes when it doesn't (native.py, every ~5 minutes, sooner when the % jumps), ended when the
// window resets. With the push-to-start token on file, procmon also starts one when a new window opens.
import ActivityKit
import Foundation

@MainActor
final class LiveWindow {
    static let shared = LiveWindow()
    private var watching: Set<String> = []
    private var startWatch = false
    private var cleared = false

    var on: Bool {
        get { UserDefaults.standard.object(forKey: "liveWindow") as? Bool ?? false }
        set { UserDefaults.standard.set(newValue, forKey: "liveWindow") }
    }
    var allowed: Bool { ActivityAuthorizationInfo().areActivitiesEnabled }

    func sync(_ g: Glance) async {
        let running = Activity<WindowAttributes>.activities
        if !on {
            // a card left from when it was on by default, and the token procmon starts new ones with
            if !cleared || !running.isEmpty { cleared = true; await endAll(forgetStart: true) }
            return
        }
        guard allowed, g.window.open, let start = g.window.start else {
            if !g.window.open { await endAll(forgetStart: false) }
            return
        }
        let content = ActivityContent(state: WindowAttributes.ContentState(g), staleDate: Date().addingTimeInterval(900))
        var current: Activity<WindowAttributes>?
        for a in running {
            if a.attributes.windowStart == start, current == nil { current = a }
            else { await a.end(ActivityContent(state: WindowAttributes.ContentState(g), staleDate: nil), dismissalPolicy: .immediate) }
        }
        if let current {
            await current.update(content)
            watch(current)
            return
        }
        do {
            watch(try Activity.request(attributes: WindowAttributes(windowStart: start), content: content, pushType: .token))
        } catch {
            // no push entitlement in this build: still show it, updated from the app
            if let a = try? Activity.request(attributes: WindowAttributes(windowStart: start), content: content, pushType: nil) {
                watch(a)
            }
        }
    }

    private func watch(_ a: Activity<WindowAttributes>) {
        guard !watching.contains(a.id) else { return }
        watching.insert(a.id)
        Task {
            for await data in a.pushTokenUpdates {
                await API.registerActivity(token: data.map { String(format: "%02x", $0) }.joined(), kind: "update")
            }
        }
    }

    /// iOS 17.2+: a token procmon can use to start the card itself when a new window opens.
    func watchPushToStart() {
        guard !startWatch, on else { return }
        startWatch = true
        Task {
            for await data in Activity<WindowAttributes>.pushToStartTokenUpdates {
                guard self.on else { continue }
                await API.registerActivity(token: data.map { String(format: "%02x", $0) }.joined(), kind: "start")
            }
        }
    }

    func endAll(forgetStart: Bool) async {
        for a in Activity<WindowAttributes>.activities {
            if let tok = a.pushToken { await API.forgetActivity(token: tok.map { String(format: "%02x", $0) }.joined()) }
            await a.end(nil, dismissalPolicy: .immediate)
        }
        if forgetStart { _ = try? await API.request("/api/app/activity", method: "DELETE", body: ["token": "0", "kind": "start"]) }
    }

    func setOn(_ value: Bool, glance: Glance?) async {
        on = value
        if value {
            watchPushToStart()
            if let glance { await sync(glance) }
        } else {
            await endAll(forgetStart: true)
        }
    }
}
