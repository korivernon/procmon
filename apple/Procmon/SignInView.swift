// Sign in once with procmon's own check (ahïa ID's owner, or the procmon password when ahïa ID is down); after
// that the app opens with Face ID.
import SwiftUI
import UIKit

struct SignInView: View {
    @EnvironmentObject var model: AppModel
    @AppStorage("lastUsername") private var username = "soccermomkori"
    @State private var password = ""
    @State private var pin = ""
    @State private var busy = false
    @State private var error: String?
    @FocusState private var field: Field?
    enum Field { case user, password, pin }

    var body: some View {
        ScrollView {
            VStack(spacing: 28) {
                Spacer(minLength: 50)
                VStack(spacing: 14) {
                    PulseMark(size: 54)
                    Text("procmon").font(.system(size: 40, weight: .bold, design: .rounded)).foregroundStyle(PM.text)
                    Text("Every process, every project, and what the AI costs.")
                        .font(.subheadline).foregroundStyle(PM.muted).multilineTextAlignment(.center)
                }
                VStack(spacing: 12) {
                    input("Username", text: $username, f: .user)
                        .textContentType(.username).textInputAutocapitalization(.never).autocorrectionDisabled()
                    secure("Password", text: $password, f: .password).textContentType(.password)
                    secure("PIN (if you use one)", text: $pin, f: .pin).keyboardType(.numberPad)
                    if let error {
                        Text(error).font(.footnote).foregroundStyle(PM.red).frame(maxWidth: .infinity, alignment: .leading)
                    }
                    Button { Task { await go() } } label: {
                        HStack {
                            if busy { ProgressView().tint(.white) }
                            Text(busy ? "Signing in…" : "Sign in").font(.headline)
                        }
                        .frame(maxWidth: .infinity).padding(.vertical, 14)
                        .background(PM.accent, in: RoundedRectangle(cornerRadius: 14, style: .continuous))
                        .foregroundStyle(.white)
                    }
                    .disabled(busy || username.isEmpty || password.isEmpty)
                    .opacity(username.isEmpty || password.isEmpty ? 0.6 : 1)
                    .id("go")
                }
                .padding(20)
                .background(PM.card, in: RoundedRectangle(cornerRadius: 22, style: .continuous))
                Text("Uses your ahïa ID. Only procmon's owner can sign in.")
                    .font(.caption).foregroundStyle(PM.faint)
            }
            .padding(.horizontal, 22)
            .frame(maxWidth: 460)
            .frame(maxWidth: .infinity)
        }
        .scrollDismissesKeyboard(.interactively)
        .onSubmit {
            switch field {
            case .user: field = .password
            case .password: field = .pin
            default: Task { await go() }
            }
        }
        .toolbar {
            ToolbarItemGroup(placement: .keyboard) {
                Spacer()
                Button("Sign in") { Task { await go() } }.disabled(busy || password.isEmpty)
            }
        }
    }

    private func input(_ label: String, text: Binding<String>, f: Field) -> some View {
        TextField("", text: text, prompt: Text(label).foregroundStyle(PM.faint))
            .focused($field, equals: f)
            .padding(14).background(PM.sunken, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
            .foregroundStyle(PM.text)
    }

    private func secure(_ label: String, text: Binding<String>, f: Field) -> some View {
        SecureField("", text: text, prompt: Text(label).foregroundStyle(PM.faint))
            .focused($field, equals: f)
            .padding(14).background(PM.sunken, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
            .foregroundStyle(PM.text)
    }

    private func go() async {
        guard !busy, !password.isEmpty else { return }
        field = nil
        busy = true
        error = nil
        defer { busy = false }
        do {
            try await API.signIn(username: username.trimmingCharacters(in: .whitespaces), password: password,
                                 pin: pin, device: UIDevice.current.name)
            password = ""
            pin = ""
            await model.didSignIn()
        } catch {
            self.error = (error as? APIError)?.message ?? "Can't reach procmon. Check the connection and try again."
        }
    }
}

struct LockView: View {
    @EnvironmentObject var model: AppModel
    var body: some View {
        VStack(spacing: 22) {
            Spacer()
            PulseMark(size: 54)
            Text("procmon").font(.system(size: 34, weight: .bold, design: .rounded)).foregroundStyle(PM.text)
            Button { Task { await model.unlock() } } label: {
                Label("Open with \(model.biometryName)", systemImage: "faceid")
                    .font(.headline).padding(.horizontal, 22).padding(.vertical, 13)
                    .background(PM.accent, in: Capsule()).foregroundStyle(.white)
            }
            Spacer()
            Button("Sign out") { Task { await model.signOut() } }.font(.footnote).foregroundStyle(PM.muted)
                .padding(.bottom, 20)
        }
    }
}
