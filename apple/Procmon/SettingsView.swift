// Settings: the bedtime reminder's time, the Live Activity, Face ID, sign out.
import SwiftUI

struct SettingsView: View {
    @EnvironmentObject var model: AppModel
    @Environment(\.dismiss) private var dismiss
    @State private var bedtimeOn = Reminder.shared.on
    @State private var bedtime = Reminder.shared.time
    @State private var live = LiveWindow.shared.on
    @State private var jobs = JobCards.on

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(spacing: 14) {
                    Card(title: "Bedtime reminder") {
                        Toggle(isOn: $bedtimeOn) {
                            VStack(alignment: .leading, spacing: 2) {
                                Text("Remind me to start an overnight run").foregroundStyle(PM.text)
                                Text("A big Claude Code job before bed uses the hours you sleep.")
                                    .font(.caption).foregroundStyle(PM.muted)
                            }
                        }
                        if bedtimeOn {
                            DatePicker("Every evening at", selection: $bedtime, displayedComponents: .hourAndMinute)
                                .foregroundStyle(PM.text)
                        }
                    }
                    Card(title: "Lock Screen") {
                        Toggle(isOn: $live) {
                            VStack(alignment: .leading, spacing: 2) {
                                Text("Live Activity for the 5-hour window").foregroundStyle(PM.text)
                                Text(LiveWindow.shared.allowed ? "On the Lock Screen and in the Dynamic Island while a window is open."
                                                               : "Live Activities are off for procmon in Settings.")
                                    .font(.caption).foregroundStyle(PM.muted)
                            }
                        }
                        Toggle(isOn: $jobs) {
                            VStack(alignment: .leading, spacing: 2) {
                                Text("Progress of long jobs").foregroundStyle(PM.text)
                                Text("A card with what's done and left, only while a job is running.")
                                    .font(.caption).foregroundStyle(PM.muted)
                            }
                        }
                    }
                    Card(title: "Security") {
                        Toggle(isOn: $model.faceID) {
                            Text("Open with \(model.biometryName)").foregroundStyle(PM.text)
                        }
                        Button(role: .destructive) {
                            Task { await model.signOut(); dismiss() }
                        } label: {
                            Text("Sign out").frame(maxWidth: .infinity).padding(.vertical, 6)
                        }
                        .buttonStyle(.bordered).tint(PM.red)
                    }
                    Text("procmon · \(Shared.baseURL.host() ?? "")").font(.caption).foregroundStyle(PM.faint)
                }
                .padding(16)
            }
            .background(PM.bg)
            .navigationTitle("Settings")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar { ToolbarItem(placement: .confirmationAction) { Button("Done") { dismiss() } } }
            .onChange(of: bedtimeOn) { _, v in Reminder.shared.on = v; Task { await Reminder.shared.ensureScheduled() } }
            .onChange(of: bedtime) { _, v in Reminder.shared.time = v; Task { await Reminder.shared.ensureScheduled() } }
            .onChange(of: live) { _, v in Task { await LiveWindow.shared.setOn(v, glance: model.glance) } }
            .onChange(of: jobs) { _, v in Task { await JobCards.setOn(v) } }
        }
        .preferredColorScheme(.dark)
    }
}
