// How each computer is doing: online, CPU, memory, disk, how long it's been up and what needs a look. (Asked 12/29:
// "a system status for each of the computers/desktops ... so that I know where I stand".)
import SwiftUI

/// The way a computer is sold: 16 GB of memory is 16, and no decimals once it's a lot.
private func gigs(_ b: Double) -> String {
    let g = b / 1_073_741_824
    return String(format: g < 100 && g != g.rounded() ? "%.1f GB" : "%.0f GB", g)
}

private extension Computer {
    var color: Color { online ? PM.status(status) : PM.faint }
    var memory: Double? { system.flatMap { s in s.mem_used.flatMap { u in s.mem_total.map { u / max($0, 1) } } } }
    var diskUsed: Double? { system.flatMap { s in s.disk_free.flatMap { f in s.disk_total.map { 1 - f / max($0, 1) } } } }
    var headline: String { !online ? "Offline" : issues.isEmpty ? "All good" : issues[0].text }
    func has(_ word: String) -> Bool { issues.contains { $0.text.localizedCaseInsensitiveContains(word) } }
}

/// Every computer in one card; tap one for its own figures and projects.
struct ComputersCard: View {
    var list: [Computer]
    var open: (String) -> Void
    var body: some View {
        Card(title: "Computers", trailing: "\(list.filter(\.online).count) of \(list.count) online") {
            ForEach(list) { c in
                Button { open(c.name) } label: {
                    HStack(alignment: .top, spacing: 10) {
                        Circle().fill(c.color).frame(width: 9, height: 9).padding(.top, 6)
                        VStack(alignment: .leading, spacing: 2) {
                            Text(c.name).font(.subheadline.weight(.semibold)).foregroundStyle(PM.text)
                            Text(c.online ? c.headline : "Offline · \(c.error ?? "")").font(.caption)
                                .foregroundStyle(c.online && !c.issues.isEmpty ? c.color : PM.muted)
                            if c.online, let f = figures(c) { Text(f).font(.caption).foregroundStyle(PM.muted).monospacedDigit() }
                        }
                        .multilineTextAlignment(.leading)
                        Spacer()
                        if c.online { Text("\(c.running) of \(c.processes)").font(.caption).foregroundStyle(PM.muted).padding(.top, 2) }
                        Image(systemName: "chevron.right").font(.caption2.weight(.bold)).foregroundStyle(PM.faint).padding(.top, 5)
                    }
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain).accessibilityHint("Shows this computer")
                if c.id != list.last?.id { Divider().overlay(PM.card2) }
            }
        }
    }

    private func figures(_ c: Computer) -> String? {
        guard let s = c.system else { return nil }
        var out: [String] = []
        if let v = s.cpu { out.append("CPU \(Int(v.rounded()))%") }
        if let v = c.memory { out.append("Memory \(Int((v * 100).rounded()))%") }
        if let v = s.disk_free { out.append(gigs(v) + " free") }
        return out.isEmpty ? nil : out.joined(separator: " · ")
    }
}

/// The computers whose card is folded to one line, remembered on this device. (Asked 12/29: "i wanna be able to minimize
/// this? by clicking on it again".) The card itself and its name in the picker both do it.
enum FoldedComputers {
    static let key = "foldedComputers"
    static func has(_ name: String, in list: String) -> Bool { list.split(separator: "\n").contains { $0 == name } }
    static func toggle(_ name: String, in list: inout String) {
        var all = list.split(separator: "\n").map(String.init)
        if let i = all.firstIndex(of: name) { all.remove(at: i) } else { all.append(name) }
        list = all.joined(separator: "\n")
    }
}

/// One computer up close, over its projects. Tap to fold it to one line, tap again to open it.
struct ComputerCard: View {
    var c: Computer
    @AppStorage(FoldedComputers.key) private var folded = ""
    private var isFolded: Bool { FoldedComputers.has(c.name, in: folded) }

    var body: some View {
        Button { withAnimation(.snappy) { FoldedComputers.toggle(c.name, in: &folded) } } label: {
            card.contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityValue(isFolded ? "Folded" : "Open").accessibilityHint(isFolded ? "Shows its figures" : "Folds this card")
    }

    private var card: some View {
        Card {
            HStack(spacing: 10) {
                Circle().fill(c.color).frame(width: 12, height: 12).shadow(color: c.color.opacity(0.6), radius: 5)
                Text(c.name).font(.system(.title2, design: .rounded).weight(.bold)).foregroundStyle(PM.text)
                Spacer()
                if isFolded, c.online, !c.issues.isEmpty {              // a problem still shows when it's folded
                    Label("\(c.issues.count)", systemImage: "exclamationmark.triangle.fill").font(.subheadline.weight(.semibold))
                        .foregroundStyle(c.color).accessibilityLabel("\(c.issues.count) to look at")
                } else {
                    Text(c.online ? "Online" : "Offline").font(.subheadline).foregroundStyle(PM.muted)
                }
                Image(systemName: "chevron.down").font(.caption.weight(.bold)).foregroundStyle(PM.faint)
                    .rotationEffect(.degrees(isFolded ? 0 : 180))
            }
            if !isFolded { details }
        }
    }

    @ViewBuilder private var details: some View {
        ForEach(Array(c.issues.enumerated()), id: \.offset) { _, i in
            Label(i.text, systemImage: "exclamationmark.triangle.fill").font(.subheadline)
                .foregroundStyle(i.level == "red" ? PM.red : PM.amber)
        }
        if !c.online, let e = c.error { Text(e.prefix(1).uppercased() + e.dropFirst()).font(.subheadline).foregroundStyle(PM.muted) }
        if let s = c.system {
            if c.online, let v = s.cpu { bar("CPU", v / 100, "\(Int(v.rounded()))%") }
            if c.online, let v = c.memory, let u = s.mem_used, let t = s.mem_total {
                bar("Memory", v, "\(gigs(u)) of \(gigs(t))", tint: c.has("memory") ? PM.amber : PM.accent)
            }
            if let v = c.diskUsed, let f = s.disk_free, let t = s.disk_total {
                bar("Disk", v, "\(gigs(f)) free of \(gigs(t))", tint: c.has("disk") ? PM.amber : PM.accent)
            }
            Text(foot(s)).font(.caption).foregroundStyle(PM.muted)
        } else if c.online {
            Text("No system figures until procmon there is updated.").font(.caption).foregroundStyle(PM.muted)
        }
    }

    private func bar(_ name: String, _ part: Double, _ value: String, tint: Color = PM.accent) -> some View {
        VStack(alignment: .leading, spacing: 5) {
            HStack {
                Text(name).font(.subheadline).foregroundStyle(PM.muted)
                Spacer()
                Text(value).font(.subheadline).foregroundStyle(PM.text).monospacedDigit()
            }
            GeometryReader { g in
                ZStack(alignment: .leading) {
                    Capsule().fill(PM.card2)
                    Capsule().fill(tint).frame(width: max(4, g.size.width * min(max(part, 0), 1)))
                }
            }.frame(height: 6)
        }
        .accessibilityElement(children: .combine)
    }

    private func foot(_ s: Computer.System) -> String {
        var out: [String] = []
        if c.online, let b = s.boot {
            let h = Int(Date().timeIntervalSince1970 - b) / 3600
            out.append("Up " + (h < 1 ? "under an hour" : h < 48 ? "\(h) h" : "\(h / 24) days"))
        }
        if c.online, let b = s.battery { out.append("Battery \(b)%" + (s.charging == true ? ", plugged in" : "")) }
        if let o = s.os { out.append(o) }
        return out.joined(separator: " · ")
    }
}

#if DEBUG
#Preview("Computers") {
    let gb = 1_073_741_824.0
    func sys(_ os: String, _ cpu: Double, _ used: Double, _ mem: Double, _ free: Double, _ disk: Double) -> Computer.System {
        .init(os: os, cpu: cpu, mem_total: mem * gb, mem_used: used * gb, disk_total: disk * gb, disk_free: free * gb,
              boot: Date().timeIntervalSince1970 - 3 * 86400)
    }
    let mac = Computer(name: "MacBook Pro", hub: true, online: true, status: "amber", platform: "darwin",
                       system: sys("macOS 27.0", 41, 12.8, 16, 12.9, 460),
                       issues: [.init(level: "amber", text: "Low on disk space: 12.9 GB free")], processes: 45, running: 45)
    let list = [mac,
        Computer(name: "birkbluff", hub: false, online: true, status: "green", system: sys("Ubuntu", 14, 4.7, 11, 151, 227), issues: [], processes: 5, running: 5),
        Computer(name: "VSERVER", hub: false, online: true, status: "green", issues: [], processes: 2, running: 2),
        Computer(name: "MacBook Air", hub: false, online: false, error: "last checked in 3 h ago", status: "offline", issues: [], processes: 0, running: 0)]
    let p = ProjectStatus(id: "1", name: "ahia-ai", public_url: nil, status: "green", usage_24h: nil,
                          processes: [.init(id: "2", name: "api", status: "green", desired_state: "running")])
    return ScrollView {
        VStack(spacing: 12) {
            ComputersCard(list: list) { _ in }
            ComputerCard(c: mac)
            ComputerCard(c: list[1])
            ProjectList(on: "birkbluff", all: [p], projects: [p], machine: "birkbluff")
            ProjectList(on: "MacBook Air", all: [], projects: [], machine: "MacBook Air", offline: "hasn't checked in for 3 h")
        }.padding(16)
    }
    .background(PM.bg).preferredColorScheme(.dark)
}

#Preview("Folded") {
    let store = UserDefaults(suiteName: "folded-preview")!
    store.set("MacBook Pro\nbirkbluff", forKey: FoldedComputers.key)
    let bad = [Computer.Issue(level: "amber", text: "Low on disk space: 9.9 GB free"), .init(level: "amber", text: "Busy: more work waiting than its processor can do")]
    return VStack(spacing: 12) {
        ComputerCard(c: Computer(name: "MacBook Pro", hub: true, online: true, status: "amber", issues: bad, processes: 45, running: 44))
        ComputerCard(c: Computer(name: "birkbluff", hub: false, online: true, status: "green", issues: [], processes: 5, running: 5))
        ComputerCard(c: Computer(name: "VSERVER", hub: false, online: true, status: "amber", issues: bad, processes: 3, running: 3))
        Spacer()
    }
    .padding(16).background(PM.bg).preferredColorScheme(.dark).defaultAppStorage(store)
}

#Preview("Projects") {
    func p(_ name: String, _ status: String, _ procs: [ProjectStatus.Proc]) -> ProjectStatus {
        .init(id: name, name: name, public_url: nil, status: status, usage_24h: nil, processes: procs)
    }
    func r(_ name: String, _ status: String = "green") -> ProjectStatus.Proc { .init(id: name, name: name, status: status, desired_state: "running") }
    let list = [p("kindred", "green", [r("web")]), p("equitize", "green", [r("web2")]), p("ahia-id", "green", [r("web3")]),
                p("amtrakker", "green", [.init(id: "a", name: "amtrakker", status: "green", desired_state: "stopped", off_here: "runs on VSERVER", runs_on: "VSERVER")]),
                p("chatvel", "green", [r("web4"), r("worker4")]), p("pomtrader", "red", [r("web5"), r("scheduler", "red")]), p("new", "green", [])]
    return ScrollView { VStack(spacing: 12) { ProjectList(on: "MacBook Pro", all: list, projects: list) }.padding(16) }
        .background(PM.bg).preferredColorScheme(.dark)
}
#endif
