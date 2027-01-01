// procmon on the iPhone -- asked 12/20: the Scoreboard, Projects, Usage (Claude, AI API, storage) and Cloudflare pages as tabs, Home Screen
// widgets, a Live Activity with the live 5-hour window, an evening reminder to start a big overnight run, and a weekly
// view. Reads procmon's own JSON (the same the web pages use) with a token from /api/app/sign-in kept in the Keychain.
import LocalAuthentication
import SwiftUI
import UserNotifications
import WidgetKit

@main
struct ProcmonApp: App {
    @StateObject private var model = AppModel()
    @Environment(\.scenePhase) private var phase

    init() { JobCards.start() }         // here, not in a view: iOS also launches the app in the background for a card

    var body: some Scene {
        WindowGroup {
            RootView()
                .environmentObject(model)
                .preferredColorScheme(.dark)
                .tint(PM.accent)
                .onOpenURL { model.open($0) }
        }
        .onChange(of: phase) { _, p in
            switch p {
            case .active: Task { await model.becameActive() }
            case .background: model.wentAway()
            default: break
            }
        }
    }
}

enum Tab: String, Hashable { case ai, projects, usage, cloudflare }
enum UsagePart: String, Hashable { case claude, api, storage }

@MainActor
final class AppModel: ObservableObject {
    @Published var signedIn = Keychain.token != nil
    @Published var locked: Bool
    @Published var glance: Glance? = Shared.lastGlance
    @Published var error: String?
    @Published var tab: Tab = .ai
    @Published var showWeekly = false
    @Published var usagePart: UsagePart = .claude

    @AppStorage("faceID") var faceID = true
    private var leftAt: Date?

    init() {
        locked = Keychain.token != nil && UserDefaults.standard.object(forKey: "faceID") as? Bool ?? true
    }

    var biometryName: String {
        let c = LAContext()
        _ = c.canEvaluatePolicy(.deviceOwnerAuthenticationWithBiometrics, error: nil)
        switch c.biometryType {
        case .faceID: return "Face ID"
        case .touchID: return "Touch ID"
        case .opticID: return "Optic ID"
        default: return "your passcode"
        }
    }

    func unlock() async {
        let c = LAContext()
        c.localizedFallbackTitle = "Use Passcode"
        var err: NSError?
        guard c.canEvaluatePolicy(.deviceOwnerAuthentication, error: &err) else { locked = false; return }
        if (try? await c.evaluatePolicy(.deviceOwnerAuthentication, localizedReason: "Open procmon")) == true {
            locked = false
            await refresh()
        }
    }

    func becameActive() async {
        guard signedIn else { return }
        // back within two minutes: no Face ID again
        if faceID, let t = leftAt, Date().timeIntervalSince(t) > 120 { locked = true }
        leftAt = nil
        if locked { await unlock() } else { await refresh() }
        Reminder.shared.refreshText(glance)
    }

    func wentAway() {
        leftAt = Date()
        WidgetCenter.shared.reloadAllTimelines()
    }

    func refresh() async {
        guard signedIn, !locked else { return }
        do {
            let g = try await API.glance()
            glance = g
            error = nil
            await LiveWindow.shared.sync(g)
            await JobCards.sendStart()
        } catch let e as APIError where e.signedOut {
            await signOut()
        } catch {
            self.error = (error as? APIError)?.message ?? "Can't reach procmon right now."
        }
    }

    func didSignIn() async {
        signedIn = true
        locked = false
        await refresh()
        WidgetCenter.shared.reloadAllTimelines()
        LiveWindow.shared.watchPushToStart()
        await Reminder.shared.ensureScheduled()
    }

    func signOut() async {
        await LiveWindow.shared.endAll(forgetStart: true)
        await JobCards.stop()
        await API.signOut()
        signedIn = false
        locked = false
        glance = nil
        WidgetCenter.shared.reloadAllTimelines()
    }

    /// Claude's pacing lives in Usage (asked 12/30: "Claude and and usage should be grouped together under the same tab").
    func openUsage(_ part: UsagePart) { usagePart = part; tab = .usage }

    /// procmon://claude, procmon://weekly, ... from the widgets, the reminder and the Live Activity.
    func open(_ url: URL) {
        switch url.host() ?? "" {
        case "claude", "window": openUsage(.claude)
        case "weekly": tab = .ai; showWeekly = true
        case "projects": tab = .projects
        case "usage": tab = .usage
        case "api": openUsage(.api)
        case "cloudflare": tab = .cloudflare
        default: tab = .ai
        }
    }
}

struct RootView: View {
    @EnvironmentObject var model: AppModel

    var body: some View {
        ZStack {
            PM.bg.ignoresSafeArea()
            if !model.signedIn {
                SignInView()
            } else if model.locked {
                LockView()
            } else {
                TabView(selection: $model.tab) {
                    AIView().tabItem { Label("Scoreboard", systemImage: "trophy") }.tag(Tab.ai)
                    ProjectsView().tabItem { Label("Projects", systemImage: "square.stack.3d.up") }.tag(Tab.projects)
                    UsageView().tabItem { Label("Usage", systemImage: "chart.bar") }.tag(Tab.usage)
                    CloudflareView().tabItem { Label("Cloudflare", systemImage: "cloud") }.tag(Tab.cloudflare)
                }
            }
        }
        .task {
            UNUserNotificationCenter.current().delegate = NotificationRouter.shared
            NotificationRouter.shared.model = model
            if model.signedIn {
                LiveWindow.shared.watchPushToStart()
                if model.locked { await model.unlock() } else { await model.refresh() }
            }
        }
    }
}

/// Tapping the bedtime reminder opens Claude in Usage.
final class NotificationRouter: NSObject, UNUserNotificationCenterDelegate {
    static let shared = NotificationRouter()
    weak var model: AppModel?

    func userNotificationCenter(_ center: UNUserNotificationCenter, didReceive response: UNNotificationResponse) async {
        await MainActor.run { model?.openUsage(.claude) }
    }

    func userNotificationCenter(_ center: UNUserNotificationCenter, willPresent n: UNNotification) async -> UNNotificationPresentationOptions {
        [.banner, .sound]
    }
}

/// A screen's top: the pulse, a title, and the line under it.
struct ScreenHeader: View {
    var title: String
    var sub: String?
    var settings: (() -> Void)?
    var body: some View {
        HStack(alignment: .center, spacing: 12) {
            PulseMark(size: 22)
            VStack(alignment: .leading, spacing: 1) {
                Text(title).font(.system(.largeTitle, design: .rounded).weight(.bold)).foregroundStyle(PM.text)
                if let sub { Text(sub).font(.subheadline).foregroundStyle(PM.muted) }
            }
            Spacer()
            if let settings {
                Button(action: settings) {
                    Image(systemName: "gearshape").font(.title3).foregroundStyle(PM.muted)
                        .frame(width: 44, height: 44).contentShape(Rectangle())
                }.accessibilityLabel("Settings")
            }
        }
        .padding(.top, 6)
    }
}

/// Loading / error / empty states, shared by the tabs.
struct Placeholder: View {
    var error: String?
    var retry: () async -> Void
    var body: some View {
        VStack(spacing: 12) {
            if let error {
                Image(systemName: "wifi.exclamationmark").font(.largeTitle).foregroundStyle(PM.amber)
                Text(error).font(.subheadline).foregroundStyle(PM.muted).multilineTextAlignment(.center)
                Button("Try again") { Task { await retry() } }.buttonStyle(.bordered)
            } else {
                ProgressView().tint(PM.muted)
            }
        }
        .frame(maxWidth: .infinity, minHeight: 240)
    }
}
