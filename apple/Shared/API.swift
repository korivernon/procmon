// procmon over HTTPS: the token from /api/app/sign-in rides in the Keychain (shared with the widgets), the last glance
// in the App Group so a widget or the Live Activity always has something to draw.
import Foundation
import Security

enum Shared {
    static let group = "group.com.ahiasolutions.procmon"
    static var defaults: UserDefaults { UserDefaults(suiteName: group) ?? .standard }

    /// procmon itself; the simulator can point at a test server with `defaults write ... baseURL`.
    static var baseURL: URL {
        if let s = defaults.string(forKey: "baseURL") ?? UserDefaults.standard.string(forKey: "baseURL"),
           let u = URL(string: s) { return u }
        return URL(string: "https://procmon.ahiasolutions.com")!
    }

    static var lastGlance: Glance? {
        get { defaults.data(forKey: "glance").flatMap { try? JSONDecoder().decode(Glance.self, from: $0) } }
        set { defaults.set(newValue.flatMap { try? JSONEncoder().encode($0) }, forKey: "glance") }
    }
}

enum Keychain {
    private static let service = "com.ahiasolutions.procmon.token"
    private static let group = "W7NWZ2CVC5.com.ahiasolutions.procmon"

    private static func base(_ withGroup: Bool) -> [String: Any] {
        var q: [String: Any] = [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: service,
                                kSecAttrAccount as String: "app"]
        if withGroup { q[kSecAttrAccessGroup as String] = group }
        return q
    }

    static var token: String? {
        get {
            for g in [true, false] {
                var q = base(g)
                q[kSecReturnData as String] = true
                q[kSecMatchLimit as String] = kSecMatchLimitOne
                var out: AnyObject?
                if SecItemCopyMatching(q as CFDictionary, &out) == errSecSuccess, let d = out as? Data {
                    return String(data: d, encoding: .utf8)
                }
            }
            return nil
        }
        set {
            for g in [true, false] { SecItemDelete(base(g) as CFDictionary) }
            guard let v = newValue, let d = v.data(using: .utf8) else { return }
            for g in [true, false] {
                var q = base(g)
                q[kSecValueData as String] = d
                // readable by the widgets after the first unlock, so they refresh overnight with a locked phone
                q[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
                if SecItemAdd(q as CFDictionary, nil) == errSecSuccess { return }   // no shared group (simulator): app only
            }
        }
    }
}

struct APIError: LocalizedError {
    var message: String
    var signedOut = false
    var errorDescription: String? { message }
}

enum API {
    static func request(_ path: String, method: String = "GET", body: [String: Any]? = nil, auth: Bool = true,
                        timeout: TimeInterval = 20) async throws -> Data {
        var r = URLRequest(url: URL(string: path, relativeTo: Shared.baseURL)!, timeoutInterval: timeout)
        r.httpMethod = method
        r.setValue("application/json", forHTTPHeaderField: "Accept")
        if auth, let t = Keychain.token { r.setValue("Bearer \(t)", forHTTPHeaderField: "Authorization") }
        if let body {
            r.setValue("application/json", forHTTPHeaderField: "Content-Type")
            r.httpBody = try JSONSerialization.data(withJSONObject: body)
        }
        let (data, resp) = try await URLSession.shared.data(for: r)
        let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
        if code == 401 {
            let msg = (try? JSONSerialization.jsonObject(with: data) as? [String: Any])?["error"] as? String
            throw APIError(message: msg ?? "Signed out.", signedOut: auth)
        }
        // a sign-in page instead of JSON means the token wasn't accepted
        if (resp as? HTTPURLResponse)?.value(forHTTPHeaderField: "Content-Type")?.contains("text/html") == true {
            throw APIError(message: "procmon asked to sign in again.", signedOut: true)
        }
        guard (200..<300).contains(code) else {
            let msg = (try? JSONSerialization.jsonObject(with: data) as? [String: Any])?["error"] as? String
            throw APIError(message: msg ?? "procmon answered \(code).")
        }
        return data
    }

    static func get<T: Decodable>(_ path: String, as: T.Type = T.self, timeout: TimeInterval = 20) async throws -> T {
        try JSONDecoder().decode(T.self, from: try await request(path, timeout: timeout))
    }

    static func signIn(username: String, password: String, pin: String, device: String) async throws {
        let d = try await request("/api/app/sign-in", method: "POST",
                                  body: ["username": username, "password": password, "pin": pin, "device": device], auth: false)
        guard let t = (try JSONSerialization.jsonObject(with: d) as? [String: Any])?["token"] as? String else {
            throw APIError(message: "procmon didn't send a token.")
        }
        Keychain.token = t
    }

    static func signOut() async {
        _ = try? await request("/api/app/sign-out", method: "POST", timeout: 8)
        Keychain.token = nil
        Shared.lastGlance = nil
    }

    /// The glance, kept in the App Group for the widgets and the Live Activity.
    @discardableResult
    static func glance() async throws -> Glance {
        let g: Glance = try await get("/api/app/glance", timeout: 45)
        Shared.lastGlance = g
        return g
    }

    static func registerActivity(token: String, kind: String) async {
        _ = try? await request("/api/app/activity", method: "POST",
                               body: ["token": token, "kind": kind, "environment": PushEnvironment.current])
    }

    static func forgetActivity(token: String) async {
        _ = try? await request("/api/app/activity", method: "DELETE", body: ["token": token])
    }
}

/// Which Apple push service this build's tokens belong to (a TestFlight build is production; Xcode installs are not).
enum PushEnvironment {
    static let current: String = {
        guard let url = Bundle.main.url(forResource: "embedded", withExtension: "mobileprovision"),
              let data = try? Data(contentsOf: url) else {
            #if DEBUG
            return "development"
            #else
            return "production"
            #endif
        }
        let text = String(decoding: data, as: UTF8.self)
        guard let r = text.range(of: "<key>aps-environment</key>") else { return "production" }
        return text[r.upperBound...].prefix(80).contains("development") ? "development" : "production"
    }()
}
