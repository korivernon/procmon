// The long-job card on the Lock Screen and in the Dynamic Island (jobs.py).
import ActivityKit
import SwiftUI
import WidgetKit

struct JobLiveActivity: Widget {
    var body: some WidgetConfiguration {
        ActivityConfiguration(for: JobAttributes.self) { ctx in
            LockScreenJob(s: ctx.state, stale: ctx.isStale)
                .activityBackgroundTint(PM.bg.opacity(0.92))
                .activitySystemActionForegroundColor(PM.text)
                .widgetURL(URL(string: "procmon://projects"))
        } dynamicIsland: { ctx in
            let s = ctx.state
            return DynamicIsland {
                DynamicIslandExpandedRegion(.leading) {
                    Text(s.headline).font(.title3.weight(.bold)).monospacedDigit().padding(.leading, 4)
                }
                DynamicIslandExpandedRegion(.trailing) {
                    Text("\(s.done) of \(s.total)").font(.subheadline).monospacedDigit().foregroundStyle(.secondary).padding(.trailing, 4)
                }
                DynamicIslandExpandedRegion(.bottom) {
                    VStack(alignment: .leading, spacing: 6) {
                        Text(s.title).font(.caption).foregroundStyle(.secondary).lineLimit(1)
                        ProgressView(value: s.fraction).tint(JobRing.color(s))
                        if let doing = s.doing { Text(doing).font(.caption).lineLimit(1) }
                        JobFoot(s: s, stale: ctx.isStale)
                    }
                    .padding(.horizontal, 6)
                }
            } compactLeading: {
                JobRing(s: s, line: 3).frame(width: 16, height: 16)
            } compactTrailing: {
                Text(s.finished ? "Done" : "\(s.left)").font(.caption.weight(.semibold)).monospacedDigit().foregroundStyle(JobRing.color(s))
            } minimal: {
                JobRing(s: s, line: 3).frame(width: 16, height: 16)
            }
            .widgetURL(URL(string: "procmon://projects"))
            .keylineTint(JobRing.color(s))
        }
    }
}

struct JobRing: View {
    var s: JobAttributes.ContentState
    var line: CGFloat

    static func color(_ s: JobAttributes.ContentState) -> Color { s.finished ? PM.green : s.quiet ? PM.amber : PM.accent }

    var body: some View {
        ZStack {
            Circle().stroke(PM.card2, lineWidth: line)
            Circle().trim(from: 0, to: s.fraction).stroke(Self.color(s), style: StrokeStyle(lineWidth: line, lineCap: .round))
                .rotationEffect(.degrees(-90))
        }
        .padding(line / 2)
    }
}

struct JobUpdated: View {
    var s: JobAttributes.ContentState
    var stale: Bool

    var body: some View {
        let late = !s.finished && (s.quiet || stale)
        Text(late ? "No update since \(Fmt.time(s.updatedDate))" : "\(s.finished ? "At" : "Updated") \(Fmt.time(s.updatedDate))")
            .foregroundStyle(late ? PM.amber : PM.muted).lineLimit(1)
    }
}

/// When it was last heard from, and when it should be done.
struct JobFoot: View {
    var s: JobAttributes.ContentState
    var stale: Bool

    var body: some View {
        HStack {
            JobUpdated(s: s, stale: stale)
            Spacer(minLength: 8)
            if !stale, let finish = s.finish { Text(finish).foregroundStyle(PM.muted).lineLimit(1) }
        }
        .font(.caption2)
    }
}

struct LockScreenJob: View {
    var s: JobAttributes.ContentState
    var stale = false

    var body: some View {
        HStack(spacing: 14) {
            ZStack {
                JobRing(s: s, line: 7)
                if s.finished {
                    Image(systemName: "checkmark").font(.system(size: 20, weight: .bold)).foregroundStyle(PM.green)
                } else {
                    Text(Fmt.pct(floor(s.fraction * 100))).font(.system(size: 15, weight: .bold, design: .rounded)).monospacedDigit()
                        .foregroundStyle(PM.text)
                }
            }
            .frame(width: 58, height: 58)
            VStack(alignment: .leading, spacing: 4) {
                Text(s.title).font(.caption.weight(.semibold)).foregroundStyle(PM.muted).lineLimit(1)
                HStack(alignment: .firstTextBaseline) {
                    Text(s.headline).font(.title3.weight(.bold)).foregroundStyle(PM.text)
                    Spacer(minLength: 8)
                    Text("\(s.done) of \(s.total) done").font(.caption).foregroundStyle(PM.muted)
                }
                .monospacedDigit().lineLimit(1)
                ProgressView(value: s.fraction).tint(JobRing.color(s))
                if let doing = s.doing { Text(doing).font(.caption).foregroundStyle(PM.text).lineLimit(1).minimumScaleFactor(0.85) }
                JobFoot(s: s, stale: stale)
            }
        }
        .padding(16)
        .background(PM.bg)          // dark in light mode too: the text is drawn for it
    }
}

#Preview("Job", as: .content, using: JobAttributes(job: "sample", run: 0)) { JobLiveActivity() } contentStates: {
    JobAttributes.ContentState(title: "Vitals: reading documents", done: 4, total: 216, updated: Date.now.timeIntervalSince1970, phase: "running",
                               now: "3 readers working · about 4 a minute", eta: Date.now.timeIntervalSince1970 + 3200)
    JobAttributes.ContentState(title: "Vitals: reading documents", done: 130, total: 216, updated: Date.now.timeIntervalSince1970, phase: "quiet")
    JobAttributes.ContentState(title: "Vitals: reading documents", done: 216, total: 216, updated: Date.now.timeIntervalSince1970, phase: "done")
}
