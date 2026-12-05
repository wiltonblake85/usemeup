import SwiftUI

/// The drop-down under the menu bar item.
///
/// The whole detailed view, and since 2026-11-04 the only one: every window's
/// figures and its burn-up chart (here since 2026-09-25), and for each weekly
/// window the week as seven daily bars above that chart. The bars were the
/// last thing only the web page showed; with them here the page was removed,
/// so one click shows everything and there is no second window to keep open.
struct PanelView: View {
    @EnvironmentObject var store: UsageStore
    @ObservedObject private var prefs = WindowPrefs.shared
    /// The windows' natural height, measured, so the drop-down can stop at
    /// the bottom of the screen and scroll rather than run off it.
    @State private var windowsHeight: CGFloat = 0

    /// Weekly windows first, the 5-hour window under them. The long windows are
    /// the ones you plan against; the short one is a footnote until it bites.
    private var ordered: [UsageWindow] {
        let rank = ["weekly_all": 0, "weekly_scoped": 1, "session": 2]
        return store.windows.sorted { (rank[$0.key] ?? 9) < (rank[$1.key] ?? 9) }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            header
            Divider()

            // First, above the figures: when the sign-in needs doing, nothing
            // below it can be trusted to stay current until it is done.
            if !linkFailed, let s = store.payload?.signin, s.message != nil {
                SignInNotice(info: s).padding(16)
                Divider()
            }

            if case .failed(let why) = store.link {
                problem(why)
            } else if ordered.isEmpty && !store.allWindows.isEmpty {
                problem("Every window is turned off. Choose which to show in Settings.")
            } else if ordered.isEmpty {
                // A signed-out Mac already said why above; repeating the
                // server's error under it would say it twice.
                if store.payload?.signin?.signedOut != true {
                    problem(firstRunHint(store.fetchError) ?? "Waiting for the first reading…")
                }
            } else {
                scrolling(windowsList)
            }

            Divider()
            footer
        }
        .frame(width: 540)
        .onAppear { Task { await store.refresh() } }
    }

    /// The tallest the windows may stand: the screen below the menu bar, less
    /// the header, the footer and a margin. Three windows on, each with its
    /// charts, run past the bottom of a 13-inch screen.
    private var windowsMaxHeight: CGFloat {
        let screen = NSScreen.main?.visibleFrame.height ?? 900
        return max(320, screen - 190)
    }

    /// Natural height while it fits; past that, a fixed height that scrolls.
    /// Until the first measurement arrives it takes the cap, never zero, so a
    /// first open is never a sliver.
    private func scrolling<V: View>(_ content: V) -> some View {
        ScrollView(.vertical) {
            content.background(GeometryReader { g in
                Color.clear.preference(key: WindowsHeight.self, value: g.size.height)
            })
        }
        .scrollBounceBehavior(.basedOnSize)
        .frame(height: min(windowsHeight > 0 ? windowsHeight : windowsMaxHeight, windowsMaxHeight))
        .onPreferenceChange(WindowsHeight.self) { windowsHeight = $0 }
    }

    private var windowsList: some View {
        VStack(alignment: .leading, spacing: 0) {
            if !store.isLive, store.payload?.signin?.signedOut != true {
                // Since 0.1.5 it also says why, so a grey bar is never a guess.
                Text("Not live: these figures are from \(store.payload?.staleLabel ?? "an earlier reading").\(store.payload?.staleWhy.map { " " + $0 } ?? "") UseMeUp keeps trying.")
                    .font(.system(size: 11)).foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
                    .padding(.bottom, 12)
            }
            VStack(alignment: .leading, spacing: 0) {
                ForEach(Array(ordered.enumerated()), id: \.element.id) { i, w in
                    if i > 0 { Divider().padding(.vertical, 14) }
                    WindowRow(window: w)
                }
            }
            // Faded, not hidden: the last figures are still worth
            // seeing, as long as nobody mistakes them for current ones.
            .opacity(store.isLive ? 1 : 0.5)
        }
        .padding(16)
    }

    private var linkFailed: Bool {
        if case .failed = store.link { return true }
        return false
    }

    private var header: some View {
        HStack {
            Text("UseMeUp").font(.system(size: 13, weight: .semibold))
            Spacer()
            Button { Task { await store.refresh() } } label: {
                Image(systemName: "arrow.clockwise").font(.system(size: 11))
            }
            .buttonStyle(.borderless)
            .help("Refresh now")
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 10)
    }

    /// A fresh download reads the Claude Code status line, which stays empty
    /// until the status line is set up and one message is sent in Claude Code.
    /// Someone who never uses Claude Code in a terminal would wait forever, so
    /// when this app started the server, point at the other way in too.
    private func firstRunHint(_ error: String?) -> String? {
        guard let e = error else { return nil }
        guard e.hasPrefix("No status line reading"), store.link == .spawned else { return e }
        return e + "\n\nOr open Settings and set Rate limits from to Usage endpoint. It asks Anthropic directly with the sign-in Claude Code saved in your Keychain, so it sees usage from Cowork and claude.ai too. If you rarely open Claude Code, also turn on the renew option under it."
    }

    private func problem(_ text: String) -> some View {
        Text(text).font(.system(size: 11)).foregroundStyle(.secondary)
            .fixedSize(horizontal: false, vertical: true)
            .padding(16)
    }

    private var footer: some View {
        VStack(alignment: .leading, spacing: 8) {
            if ordered.contains(where: { !($0.daily?.days ?? []).isEmpty }) {
                DailyLegend(unsampled: ordered.contains { w in
                    (w.daily?.days ?? []).contains { $0.estimatedPct > 0.005 }
                }, restarted: ordered.contains { w in
                    (w.daily?.days ?? []).contains { $0.isBefore }
                })
            }
            if !ordered.isEmpty {
                BurnLegend(restarted: ordered.contains { ($0.earlier ?? []).count > 1 })
            }
            if let p = store.payload, let hours = p.hoursLabel, let days = p.sampleDays {
                // The pace model is only as good as the rhythm behind it, so the
                // rhythm is stated rather than hidden in a tooltip.
                Text("Working day: \(hours) · learned from \(days) days")
                    .font(.system(size: 10)).foregroundStyle(.tertiary)
                    .fixedSize(horizontal: false, vertical: true)
            }
            HStack(spacing: 12) {
                Button("Settings…") { SettingsWindow.shared.show() }
                Spacer()
                Button("Quit") { NSApp.terminate(nil) }
            }
            .buttonStyle(.borderless)
            .font(.system(size: 11))
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 10)
    }
}

private struct WindowRow: View {
    @EnvironmentObject var store: UsageStore
    let window: UsageWindow

    private var support: String {
        [window.kicker, window.detail].filter { !$0.isEmpty }.joined(separator: " · ")
    }

    private var nudge: String? {
        guard let n = window.nudge, !n.isEmpty else { return nil }
        return n
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(alignment: .firstTextBaseline, spacing: 6) {
                Text(window.label).font(.system(size: 12, weight: .semibold))
                Spacer()
                // The call, beside the figure it is about, so a glance gets
                // both: "Ease up 61%".
                if let n = nudge {
                    Text(n)
                        .font(.system(size: 11, weight: .semibold))
                        .foregroundStyle(window.severity == .calm ? Color.secondary : window.severity.color)
                }
                Text(window.shortPct)
                    .font(.system(size: 20, weight: .semibold, design: .rounded))
                    .monospacedDigit()
                    .foregroundStyle(window.severity == .calm ? Color.primary : window.severity.color)
            }

            // Where it ends up, first and largest. The pace verdict describes
            // the slope; the landing figure is the thing being asked about.
            Text(window.headline.sentenceCased)
                .font(.system(size: 13, weight: .semibold))
                .foregroundStyle(window.severity == .calm ? Color.primary : window.severity.color)
                .fixedSize(horizontal: false, vertical: true)

            if let a = window.advice, !a.isEmpty {
                Text(a)
                    .font(.system(size: 11, weight: .medium))
                    .fixedSize(horizontal: false, vertical: true)
            }

            // The week by day, then the same week as a line: one column per
            // day in both, so a bar and its stretch of line sit together.
            if let d = window.daily, !(d.days ?? []).isEmpty {
                DailyChart(window: window, daily: d)
                    .padding(.top, 6)
                if let t = d.today, !t.isEmpty {
                    Text(t.sentenceCased)
                        .font(.system(size: 11)).foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                }
                if let n = d.note, !n.isEmpty {
                    Text(n.sentenceCased)
                        .font(.system(size: 10)).foregroundStyle(.tertiary)
                        .fixedSize(horizontal: false, vertical: true)
                }
            } else if let e = window.daily?.error {
                Text("The daily bars could not be drawn: \(e)")
                    .font(.system(size: 10)).foregroundStyle(.tertiary)
                    .fixedSize(horizontal: false, vertical: true)
            }

            BurnChart(window: window)
                .padding(.top, window.daily?.days?.isEmpty == false ? 10 : 4)

            // Once only: "On pace" up top already says "on pace".
            if nudge?.lowercased() != window.verdict.lowercased() {
                Text(window.verdict.sentenceCased)
                    .font(.system(size: 11)).foregroundStyle(.secondary)
            }

            // Kicker and burn rate are one supporting line, not two.
            Text(support).font(.system(size: 10)).foregroundStyle(.tertiary)
                .fixedSize(horizontal: false, vertical: true)

            // Minutes are the finest unit shown, so a minute tick is enough,
            // and a TimelineView stops ticking while the drop-down is closed.
            TimelineView(.everyMinute) { _ in
                if let left = store.resetsIn(window) {
                    Text("Resets in \(left)").font(.system(size: 10)).foregroundStyle(.tertiary)
                }
            }
        }
    }
}

/// The windows' natural height, reported up from inside the ScrollView.
private struct WindowsHeight: PreferenceKey {
    static let defaultValue: CGFloat = 0
    static func reduce(value: inout CGFloat, nextValue: () -> CGFloat) { value = max(value, nextValue()) }
}
