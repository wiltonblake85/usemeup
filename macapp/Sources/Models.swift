import SwiftUI

/// How much attention a window deserves. Three steps, not a gradient: the bar
/// has one glyph and the eye gets one decision out of it.
enum Severity: Int, Comparable {
    case calm = 0, watch = 1, alert = 2

    static func < (a: Severity, b: Severity) -> Bool { a.rawValue < b.rawValue }

    var color: Color {
        switch self {
        case .calm:  return .green
        // Amber-leaning rather than pure yellow, which washes out against a
        // light menu bar.
        case .watch: return Color(red: 0.90, green: 0.68, blue: 0.0)
        case .alert: return .red
        }
    }
}

struct UsageWindow: Codable, Identifiable {
    let key: String
    let label: String
    let usedPct: Double
    /// Where this window ends up: the answer, not the slope.
    let headline: String
    /// What change lands this window at 100% by reset. Absent while it is green.
    let advice: String?
    let verdict: String
    /// The verdict as a two- or three-word instruction ("Ease up"). Optional so
    /// an older server without the field still decodes.
    let nudge: String?
    let tone: String
    let state: String
    let kicker: String
    let detail: String
    let basis: String
    let resetsAt: String?
    let overCap: Bool
    let resetsIn: Int?

    // The burn-up chart, present when the app asks /api/menubar?series=1.
    // Epoch seconds; each point is [t, percent].
    let t0: Double?
    let t1: Double?
    let now: Double?
    let yMax: Double?
    let reference: [[Double]]?
    let observed: [[Double]]?
    let projection: [[Double]]?
    /// When this window's meter went back to 0% before its reset (a plan
    /// change does that, and Anthropic sometimes does), and what the meter
    /// read up to then. `observed` and `reference` start at the restart.
    /// Absent from a server older than 0.1.9 and in any ordinary window.
    let restartAt: Double?
    let earlier: [[Double]]?

    /// The week as seven bars (panel.daily_view), on weekly windows only, and
    /// only with ?series=1. Absent from a server older than 0.1.8.
    let daily: DailyView?

    var id: String { key }

    /// `state` is the whole answer; the server's chart_state already weighed
    /// proximity, pace and the projected crossing. Reading `tone` here as well
    /// is what previously made amber unreachable, since every window ahead of
    /// pace carried both tone "warning" and state "alert".
    var severity: Severity {
        switch state {
        case "alert": return .alert
        case "watch": return .watch
        default:      return .calm
        }
    }

    /// What the bar shows for this window: a whole number, no decimal point.
    /// 84.4 and 84.6 are the same fact at menu bar size.
    var shortPct: String { "\(Int(usedPct.rounded()))%" }

    /// The name this window goes by in the menu bar, where every character
    /// costs width. A model-scoped window is named by its model's initial
    /// ("Fable" -> "F"); the panel underneath spells everything out.
    var barName: String {
        switch key {
        case "session":           return "5h"
        case "weekly_all":        return "All"
        case "weekly_oauth_apps": return "Apps"
        default:                  return label.first.map { String($0).uppercased() } ?? "?"
        }
    }

    /// The figure beside the name, as a percentage. A window at its cap says
    /// so in a word, because "100%" reads as a number that might still move.
    var barValue: String { usedPct >= 100 ? "spent" : shortPct }

    // Which windows sit in the bar is the user's choice now; see WindowPrefs.

    enum CodingKeys: String, CodingKey {
        case key, label, headline, advice, verdict, nudge, tone, state, kicker, detail, basis
        case t0, t1, now, reference, observed, projection, daily, earlier
        case restartAt = "restart_at"
        case yMax      = "y_max"
        case usedPct   = "used_pct"
        case resetsAt  = "resets_at"
        case overCap   = "over_cap"
        case resetsIn  = "resets_in"
    }
}

/// A weekly window as seven daily buckets. Days are cut at the hour the week
/// resets, so the seven add up to the week's figure, and each day's share is a
/// seventh of it. The server (daily.py, panel.daily_view) does every sum and
/// writes the sentences; the app draws.
///
/// In a week whose meter went back to 0% before the reset, the days before
/// that are marked and carry no share, and each later day carries its own:
/// the 100% since the restart, spread over the time that was left.
struct DailyView: Codable {
    /// A full day's share: a seventh of the week, or after a restart a whole
    /// day's part of what was left.
    let sharePct: Double?
    /// Epoch seconds. Set only in a week whose meter restarted.
    let restartAt: Double?
    let days: [DailyBar]?
    /// "today: 11.0% of a 14.3% share, 3.3% left"
    let today: String?
    /// How the days are cut, any usage that arrived unsampled, past weeks.
    let note: String?
    let error: String?

    enum CodingKeys: String, CodingKey {
        case days, today, note, error
        case sharePct = "share_pct"
        case restartAt = "restart_at"
    }
}

struct DailyBar: Codable, Identifiable {
    /// Epoch seconds, on the burn-up chart's clock.
    let t0: Double
    let t1: Double
    /// past, today or future
    let status: String
    let usedPct: Double
    /// The part seen rising between samples five minutes apart.
    let measuredPct: Double
    /// The part that arrived while nothing was sampling, spread evenly.
    let estimatedPct: Double
    /// Today only: the share plus whatever earlier days left unspent.
    let availablePct: Double?
    /// This day's own share. Absent from a server older than 0.1.9, where
    /// every day's share is DailyView.sharePct, and on a day before a restart.
    let sharePct: Double?
    /// The day ended before the meter went back to 0%: its usage was counted
    /// by a meter that no longer exists.
    let beforeRestart: Bool?

    var id: Double { t0 }
    var isToday: Bool { status == "today" }
    var isFuture: Bool { status == "future" }
    var isBefore: Bool { beforeRestart == true }

    enum CodingKeys: String, CodingKey {
        case t0, t1, status
        case usedPct = "used_pct"
        case measuredPct = "measured_pct"
        case estimatedPct = "estimated_pct"
        case availablePct = "available_pct"
        case sharePct = "share_pct"
        case beforeRestart = "before_restart"
    }
}

/// Where Claude Code's sign-in on this Mac stands (panel.signin_view on the
/// server). The server writes the sentence; the app only decides where it goes.
struct SignInInfo: Codable, Equatable {
    /// ok, expiring, signed_out, missing, unknown
    let state: String
    /// "Thu Oct 29 at 4:50 AM", on this Mac's clock.
    let endsLabel: String?
    /// Present only when something needs doing.
    let message: String?
    /// "watch" (amber) or "alert" (red), the same words the windows use.
    let tone: String?
    /// The button's title: "Sign in" or "Sign in again".
    let action: String?

    enum CodingKeys: String, CodingKey {
        case state, message, tone, action
        case endsLabel = "ends_label"
    }

    var severity: Severity { tone == "alert" ? .alert : (tone == "watch" ? .watch : .calm) }
    var signedOut: Bool { state == "signed_out" || state == "missing" }
}

struct MenuBarPayload: Codable {
    let ok: Bool
    let error: String?
    let checkedAt: String?
    let hoursPerDay: Int?
    let hoursLabel: String?
    let sampleDays: Int?
    let worst: String?
    let windows: [UsageWindow]
    /// Absent from a server older than the app; treated as none.
    let alerts: [UsageAlert]?
    /// Added 2026-09-29; absent from an older server, which never says either.
    let signin: SignInInfo?
    /// False once the figures should stop passing as current: signed out, or
    /// stale past the server's grace period. Absent means live.
    let live: Bool?
    /// When the figures on hand were last true, while they are stale.
    let staleSince: String?
    /// The same moment as this Mac's clock reads it: "2:47 AM", or
    /// "Mon Sep 28 at 11:02 PM" on another day.
    let staleLabel: String?
    /// Added 2026-10-01: one sentence on why the figures stopped updating
    /// (panel.stale_why). Absent from an older server and while live.
    let staleWhy: String?

    enum CodingKeys: String, CodingKey {
        case ok, error, worst, windows, alerts, signin, live
        case staleWhy = "stale_why"
        case checkedAt  = "checked_at"
        case hoursPerDay = "hours_per_day"
        case hoursLabel = "hours_label"
        case sampleDays = "sample_days"
        case staleSince = "stale_since"
        case staleLabel = "stale_label"
    }
}

/// Seconds to a short human countdown. "4h 12m", "38m", "under a minute".
func countdown(_ seconds: Int) -> String {
    if seconds <= 60 { return "under a minute" }
    let m = seconds / 60, h = m / 60
    if h >= 1 { return m % 60 == 0 ? "\(h)h" : "\(h)h \(m % 60)m" }
    return "\(m)m"
}


extension String {
    /// Server strings are lowercase fragments by convention; the client decides
    /// which of them start a sentence.
    var sentenceCased: String { isEmpty ? self : prefix(1).uppercased() + dropFirst() }
}
