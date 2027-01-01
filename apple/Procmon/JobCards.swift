// Cards for long jobs: procmon starts, updates and ends them by push (jobs.py). The app only hands over the tokens:
// the one that starts a card, and each card's own. On unless turned off in Settings; nothing shows while no job runs.
//
// Nothing here listens on the main thread, and a card's token is only listened for once it has its first. iOS launches
// the app in the background for a card the server started, and asking on the main thread just as the token comes in
// froze POMTrader there until iOS ended it (12/31, its issue 1046).
import ActivityKit
import UIKit

enum JobCards {
    private static let watched = Watched()
    private static let key = "jobCards"

    static var on: Bool { UserDefaults.standard.object(forKey: key) as? Bool ?? true }
    private static let listening = Once()

    /// At launch, in the background too.
    static func start() {
        guard listening.first() else { return }
        Task.detached {
            for await t in Activity<JobAttributes>.pushToStartTokenUpdates {
                UserDefaults.standard.set(t.hex, forKey: "jobStartToken")
                await sendStart()
            }
        }
        Task.detached {
            for a in Activity<JobAttributes>.activities { follow(a) }
            for await a in Activity<JobAttributes>.activityUpdates { follow(a) }
        }
    }

    /// The start token again, on sign-in and whenever the app comes forward: the first try may have had no connection or no sign-in.
    static func sendStart() async {
        guard on, Keychain.token != nil, let t = UserDefaults.standard.string(forKey: "jobStartToken") else { return }
        await send(["token": t], name: "job-start")
    }

    static func setOn(_ value: Bool) async {
        UserDefaults.standard.set(value, forKey: key)
        if value { await sendStart() } else { await stop() }
    }

    /// Turned off or signing out: procmon forgets this phone, and the cards go.
    static func stop() async {
        await send([:], name: "job-stop", method: "DELETE")
        await Task.detached {
            for a in Activity<JobAttributes>.activities { await a.end(nil, dismissalPolicy: .immediate) }
        }.value
    }

    private static func follow(_ a: Activity<JobAttributes>) {
        Task.detached {
            guard await watched.add(a.id) else { return }
            let card: [String: Any] = ["job": a.attributes.job, "run": a.attributes.run]
            Task.detached {
                var ended = false
                for await s in a.activityStateUpdates {
                    if s == .ended { ended = true }
                    // straight to dismissed: swiped away, so it isn't started again for this run
                    if s == .dismissed { if !ended, on, a.content.state.phase != "renewed" { await send(card, name: "job-swiped", method: "DELETE") }; return }
                }
            }
            // kept awake while iOS hands the token over, or the app is put back to sleep without it and the card never moves
            let time = await Awake("job-token")
            var tries = 0
            while a.pushToken == nil, tries < 50, a.activityState == .active || a.activityState == .stale {
                try? await Task.sleep(for: .milliseconds(500))
                tries += 1
            }
            var sent = a.pushToken
            if let t = sent { await send(card.merging(["token": t.hex]) { $1 }, name: "job-card") }
            await time.end()
            for await t in a.pushTokenUpdates where t != sent {
                sent = t
                await send(card.merging(["token": t.hex]) { $1 }, name: "job-card")
            }
            await watched.remove(a.id)
        }
    }

    /// Kept awake to send it, and tried three times: without its token a card would never move.
    private static func send(_ what: [String: Any], name: String, method: String = "POST") async {
        let phone = await UIDevice.current.identifierForVendor?.uuidString ?? "unknown-phone"
        let time = await Awake(name)
        for wait in [0, 2, 5] {
            if wait > 0 { try? await Task.sleep(for: .seconds(wait)) }
            do {
                _ = try await API.request("/api/app/job-card", method: method,
                                          body: what.merging(["device": phone, "environment": PushEnvironment.current]) { $1 }, timeout: 8)
                break
            } catch let e as APIError where e.signedOut { break } catch {}
        }
        await time.end()
    }

    private actor Watched {
        private var ids: Set<String> = []
        func add(_ id: String) -> Bool { ids.insert(id).inserted }
        func remove(_ id: String) { ids.remove(id) }
    }

    private final class Once: @unchecked Sendable {
        private let lock = NSLock()
        private var done = false
        func first() -> Bool { lock.withLock { defer { done = true }; return !done } }
    }
}

/// A little time in the background, given back when done or when iOS says it's up.
@MainActor
private final class Awake {
    private var id = UIBackgroundTaskIdentifier.invalid

    init(_ name: String) {
        id = UIApplication.shared.beginBackgroundTask(withName: name) { MainActor.assumeIsolated { self.end() } }
    }

    func end() {
        guard id != .invalid else { return }
        UIApplication.shared.endBackgroundTask(id)
        id = .invalid
    }
}

private extension Data {
    var hex: String { map { String(format: "%02x", $0) }.joined() }
}
