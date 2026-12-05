"""Panel payload: the burn-up charts and daily bars, already re-based.

The pace model began as JavaScript in a web page, index.html, which was fine
while the page was the only reader. It stopped being fine the moment a second
surface (the Transom notch panel) wanted the same charts: a model that exists
twice drifts, and this one is still being tuned.

So the model lives here, in Python, and `/api/panel` and `/api/menubar` serve
it already computed. A client draws polylines and bars and prints strings.
Nothing about the pace basis, the weekday weighting or the projection is a
client's business. It started as a port of the page's `dutyWeights` /
`dutyCurve` / `paceBasis` / `paceLine`; the page itself was removed on
2026-11-04, once the menu bar drop-down drew everything it showed.
"""

from __future__ import annotations

import datetime as _dt
import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

# The working day, in hours: the value Wekesa settled on. (The removed web page
# let it be picked; nothing else ever has.)
HOURS_PER_DAY = 10

DOW = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
DOW_BLEND = 0.6      # weight on the day's own hour shape, rest from all days
DOW_SHRINK = 0.25    # pull weekday intensities a quarter of the way to flat

# Windows shorter than this stay on the wall clock. Inside a 5-hour window the
# duty model runs out of working time before the window closes and reports
# 100% elapsed with an hour still on the clock, which is true and useless.
MIN_WORKDAY_WINDOW = 36 * 3600

# Two weekly windows, in the order the panel stacks them.
PANEL_KEYS = ("weekly_all", "weekly_scoped")
PANEL_LABELS = {"weekly_all": "All models", "weekly_scoped": "Fable"}

# How many points each polyline is reduced to. A 400pt-wide chart cannot show
# more, and the payload crosses a socket on every panel open.
MAX_POINTS = 64


# ---------------------------------------------------------------- helpers

def _parse(ts: Optional[str]) -> Optional[float]:
    """ISO 8601 (with Z or offset) to epoch seconds."""
    if not ts:
        return None
    try:
        s = ts.replace("Z", "+00:00")
        d = _dt.datetime.fromisoformat(s)
        if d.tzinfo is None:
            d = d.replace(tzinfo=_dt.timezone.utc)
        return d.timestamp()
    except Exception:
        return None


def _norm(a: Sequence[float]) -> Optional[List[float]]:
    t = float(sum(a))
    return [v / t for v in a] if t > 0 else None


def _cap_top(a: Sequence[float], want: int) -> Tuple[Optional[List[float]], int]:
    """Keep the busiest `want` hours, zero the rest, renormalise."""
    ranked = sorted(((v, i) for i, v in enumerate(a)), key=lambda p: -p[0])
    keep = {i for v, i in ranked[:want] if v > 0}
    out = [max(v, 1e-9) if i in keep else 0.0 for i, v in enumerate(a)]
    return _norm(out), len(keep)


def _hr12(h: int) -> str:
    return "%d %s" % (12 if h % 12 == 0 else h % 12, "AM" if (h < 12 or h == 24) else "PM")


def _hour_ranges(hours: Sequence[int]) -> str:
    """'9 AM-8 PM', or '8 PM-2 AM, 9 AM-1 PM' when the working day is split."""
    hs = list(hours)
    if not hs:
        return ""
    runs: List[List[int]] = []
    start = prev = hs[0]
    for h in hs[1:]:
        if h == prev + 1:
            prev = h
            continue
        runs.append([start, prev])
        start = prev = h
    runs.append([start, prev])
    if len(runs) > 1 and runs[0][0] == 0 and runs[-1][1] == 23:
        first = runs.pop(0)          # a run across midnight reads as one
        runs[-1][1] = first[1] + 24
    return ", ".join("%s–%s" % (_hr12(a % 24), _hr12((b + 1) % 24)) for a, b in runs)


def _thin(pts: Sequence[Sequence[float]], cap: int = MAX_POINTS) -> List[List[float]]:
    """Even decimation that always keeps the first and last point."""
    n = len(pts)
    if n <= cap:
        return [[round(p[0], 3), round(p[1], 4)] for p in pts]
    step = (n - 1) / float(cap - 1)
    idx = sorted({int(round(i * step)) for i in range(cap)} | {0, n - 1})
    return [[round(pts[i][0], 3), round(pts[i][1], 4)] for i in idx]


# ---------------------------------------------------------------- duty model

def duty_weights(by_hour: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Per-hour weights on a 7x24 grid (Monday first), mean 1.0 per hour.

    Two things are learned, not assumed: the shape of each weekday (its busiest
    N hours carry that day's budget) and the intensity of each weekday relative
    to the others. Saturday really is lighter than Wednesday, and Sunday really
    is not a day off.
    """
    if not by_hour:
        return None
    api = by_hour.get("api") if isinstance(by_hour.get("api"), dict) else None
    if api and api.get("error"):
        api = None
    # Hours prefer the rate-limit samples: they are account-wide, so they see
    # the cloud sessions the transcript index is blind to. Transcripts stay the
    # source for the weekday split until the sampler has enough weeks for it.
    api_ok = bool(
        api
        and len(api.get("hour") or []) == 24
        and any(v > 0 for v in api["hour"])
        and (api.get("movement_pct") or 0) >= 20
        and (api.get("moving_intervals") or 0) >= 30
        and (api.get("days") or 0) >= 3
    )
    if api_ok:
        flat = list(api["hour"])
    else:
        cost = by_hour.get("cost") or []
        flat = list(cost) if any(v > 0 for v in cost) else list(by_hour.get("calls") or [])
    if len(flat) != 24 or not any(v > 0 for v in flat):
        return None

    grid = by_hour.get("dow_cost")
    grid = grid if (isinstance(grid, list) and len(grid) == 7) else None
    want = max(1, min(24, int(HOURS_PER_DAY)))

    flat_shape = _norm(flat)
    if not flat_shape:
        return None

    share = [1 / 7.0] * 7
    if grid:
        tot = [float(sum(r)) for r in grid]
        s = sum(tot)
        if s > 0:
            share = [(1 - DOW_SHRINK) * (v / s) + DOW_SHRINK / 7 for v in tot]

    w: List[List[float]] = []
    per_day_hours: List[int] = []
    for d in range(7):
        own = _norm(list(grid[d])) if grid else None
        mixed = ([DOW_BLEND * own[h] + (1 - DOW_BLEND) * flat_shape[h] for h in range(24)]
                 if own else list(flat_shape))
        shape, hours = _cap_top(mixed, want)
        if not shape:
            return None
        per_day_hours.append(hours)
        w.append([v * share[d] * 7 * 24 for v in shape])   # grid mean is 1.0/hour

    order = sorted(range(7), key=lambda i: -share[i])
    lab_shape, _ = _cap_top(flat_shape, want)
    label = _hour_ranges(sorted(i for i, v in enumerate(lab_shape or []) if v > 0))
    return {
        "w": w,
        "days": by_hour.get("days") or 0,
        "api_hours": api_ok,
        "api": api if api_ok else None,
        "hours_per_day": int(round(sum(per_day_hours) / 7.0)),
        "by_day": bool(grid),
        "heaviest": DOW[order[0]],
        "lightest": DOW[order[6]],
        "label": label,
    }


def duty_curve(t0: float, t1: float, w: List[List[float]]) -> Tuple[List[List[float]], float]:
    """Cumulative share of the window's working time, at 15-minute resolution."""
    n = max(24, min(2000, int(round((t1 - t0) / 900.0))))
    dt = (t1 - t0) / n
    pts: List[List[float]] = [[t0, 0.0]]
    acc = 0.0
    active = 0.0
    for i in range(n):
        a = t0 + dt * i
        mid = _dt.datetime.fromtimestamp(a + dt / 2)      # local time, as the JS does
        v = w[mid.weekday()][mid.hour]                    # Python weekday() is already Monday=0
        acc += v * dt
        if v > 0:
            active += dt
        pts.append([a + dt, acc])
    total = acc or 1.0
    for q in pts:
        q[1] /= total
    return pts, active / 3600.0


def duty_at(pts: List[List[float]], t: float) -> float:
    if t <= pts[0][0]:
        return 0.0
    if t >= pts[-1][0]:
        return 1.0
    lo, hi = 0, len(pts) - 1
    while hi - lo > 1:
        m = (lo + hi) // 2
        if pts[m][0] <= t:
            lo = m
        else:
            hi = m
    ta, va = pts[lo]
    tb, vb = pts[hi]
    return va + (vb - va) * (t - ta) / max(1e-9, tb - ta)


def duty_inv(pts: List[List[float]], v: float) -> Optional[float]:
    """First moment the curve reaches v, or None if it never does in-window."""
    if v <= 0:
        return pts[0][0]
    for i in range(1, len(pts)):
        if pts[i][1] >= v:
            ta, va = pts[i - 1]
            tb, vb = pts[i]
            return ta + (tb - ta) * (v - va) / max(1e-9, vb - va)
    return None


# ---------------------------------------------------------------- pace basis

# How much of a window's working time must be on the clock before its own
# slope means anything, and how much before it can stand alone. Between the two
# the window's evidence and the account's history are blended in proportion.
SLOPE_MIN_SPAN = 0.05    # ~3.5 working hours of a 70-hour week
SLOPE_FULL_SPAN = 0.25   # ~1.75 working days


def blend_slope(observed: Optional[float], prior_end: Optional[float],
                span: float) -> Tuple[Optional[float], str]:
    """Pick a slope from the window's own evidence, the account's history, or both.

    `observed` is points per unit duty measured inside this window, or None when
    there is too little of the window to measure. `prior_end` is what a full
    window of this kind usually consumes. `span` is how much duty the
    observation covers, which is the only thing that decides how far to trust it.

    Returns (slope, basis) where basis is one of observed, blend, history, none.
    `none` means say so; it must never be turned into a number downstream.
    """
    if observed is not None and prior_end is not None:
        conf = (span - SLOPE_MIN_SPAN) / (SLOPE_FULL_SPAN - SLOPE_MIN_SPAN)
        conf = min(1.0, max(0.0, conf))
        return conf * observed + (1.0 - conf) * prior_end, ("observed" if conf >= 1.0 else "blend")
    if observed is not None:
        return observed, "observed"
    if prior_end is not None:
        return prior_end, "history"
    return None, "none"


# An unused window. Below IDLE_USED_PCT nothing measurable has been spent (the
# endpoint reports whole percents, so this is a reading of 0). IDLE_EXPECTED_PTS
# is how much history must have expected by now before a zero counts as
# evidence rather than an early morning: about two working hours of a week on
# this account, and far more than the jitter of a single reading.
IDLE_USED_PCT = 1.0
IDLE_EXPECTED_PTS = 3.0
# How much of the previous window the sampler must have seen before its
# silence counts. A window caught only in its last hours proves nothing.
IDLE_LAST_COVERAGE = 0.5


def idle_window(used: float, d_now: float, prior: Optional[Dict[str, Any]]) -> bool:
    """Has this window gone unused long enough that history no longer applies?

    Found on 2026-09-23. The Fable-only window sat at 0% a day into the week
    and the panel said "landing near 78% at reset", because every week on
    record was one where Fable ran out and the blend still gave history 80% of
    the weight. The user had stopped using Fable. A forecast built from a habit
    that has ended is not a forecast.

    Two ways a zero outweighs history:

    - This window. History says a certain amount should be gone by now and none
      of it is. At IDLE_EXPECTED_PTS that is no longer an early start.
    - The previous window. If the last full window also went unused, the next
      one is expected to as well, from the moment it opens, instead of
      forecasting a run-out every reset night until the working day begins.

    Only a true zero qualifies. Once anything is spent the window is in use and
    the ordinary blend takes over, so this never hides consumption.
    """
    if used >= IDLE_USED_PCT or not prior or not prior.get("expected_end"):
        return False
    if prior["expected_end"] * d_now >= IDLE_EXPECTED_PTS:
        return True
    last_rise, last_cov = prior.get("last_rise"), prior.get("last_coverage")
    return (last_rise is not None and last_cov is not None
            and last_rise < IDLE_USED_PCT and last_cov >= IDLE_LAST_COVERAGE)


def pace_basis(win: Dict[str, Any], weights: Optional[Dict[str, Any]],
               prior: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """{'on': False} means the caller should fall back to the wall clock.

    `prior` is history.typical_full_window() for this key: what a complete
    window usually consumes, in the same units as slope. It carries the
    projection while the window is too young to speak for itself."""
    off = {"on": False}
    if not weights:
        return off
    if not win.get("window_seconds") or win["window_seconds"] < MIN_WORKDAY_WINDOW:
        return off
    p = win.get("projection") or {}
    if p.get("error") or not p.get("window_start") or not p.get("resets_at") or not p.get("now"):
        return off
    t0, t1, now = _parse(p["window_start"]), _parse(p["resets_at"]), _parse(p["now"])
    if t0 is None or t1 is None or now is None or not (t1 > t0):
        return off

    pts, active_hours = duty_curve(t0, t1, weights["w"])
    d_now = duty_at(pts, now)
    used = float(win.get("used_pct") or 0)

    # A meter that went back to zero inside the window (burn.project passes the
    # moment on as restart_at) is read from there. On 2026-12-05 a week at 22%
    # restarted at 0% on day four, and with the slope still measured from the
    # window's start it read "2% in four days, landing near 4%".
    restart = _parse(p.get("restart_at"))
    if restart is not None and not (t0 < restart <= now):
        restart = None
    d_r = duty_at(pts, restart) if restart is not None else 0.0
    lo = restart if restart is not None else t0

    # Slope measured in working time, not wall time, so an overnight gap in the
    # samples is not read as a slowdown.
    ser = []
    for s in (p.get("series") or []):
        t = _parse(s.get("t"))
        pct = s.get("pct")
        if t is not None and pct is not None and lo <= t <= now:
            ser.append((t, float(pct)))

    observed, span = None, 0.0
    if len(ser) >= 2:
        a, z = ser[0], ser[-1]
        span = duty_at(pts, z[0]) - duty_at(pts, a[0])
        if span > SLOPE_MIN_SPAN and z[1] >= a[1]:
            observed = (z[1] - a[1]) / span

    # An earlier version divided by whatever span it had and, when that was too
    # thin to trust, fell back to a slope of zero. Zero is the worst answer in
    # the set: it tells someone who has been working all morning that they will
    # finish exactly where they stand, which is how a window at 21% on day one
    # claimed it would land at 21%. Thin evidence now defers to history, and
    # when there is no history either the projection says so instead of
    # inventing a number.
    slope, basis = blend_slope(observed, (prior or {}).get("expected_end"), span)
    # A slope of zero from nothing is the failure described above. A slope of
    # zero from a window that history expected to be moving by now, and is not,
    # is a measurement.
    if idle_window(used, d_now - d_r, prior):
        slope, basis = 0.0, "idle"

    if slope is None:
        end = exhausted = None
    else:
        end = max(0.0, used + slope * (1 - d_now))
        exhausted = (duty_inv(pts, d_now + (100 - used) / slope)
                     if (slope > 0 and end > 100) else None)
    return {
        "on": True, "curve": pts, "d_now": d_now, "slope": slope, "end": end,
        "exhausted": exhausted, "basis": basis, "active_hours": active_hours,
        "observed": observed, "span": span, "prior": prior,
        "rate_per_active_hour": ((slope / active_hours)
                                 if (slope is not None and active_hours > 0) else None),
        "t0": t0, "t1": t1, "now": now, "used": used,
        "restart": restart, "d_restart": d_r,
    }


# Where the verdict starts calling a window ahead of itself. Shared with
# verdict_for so the colour and the words change on the same point.
AHEAD_GAP = 5.0

# Headroom small enough that pace stops being the question. At 95% used there
# is nothing left to pace.
NEAR_LIMIT_PCT = 95.0


def chart_state(pct: float, gap: float, will_exceed: bool = False) -> str:
    """Three states: ok, watch, alert.

    Red belongs to the limit, not to the slope. A window is red when it is
    spent, when the headroom left is negligible, or when the model says it
    crosses 100 before it resets. Running ahead of pace is amber: a warning
    about where this is going, not a report that it arrived.

    An earlier version had two states and made alert fire at gap > 5, the same
    point verdict_for starts saying "slightly ahead". That collapsed amber out
    of existence: every window ahead of pace went straight to red, so red
    stopped meaning anything.

    Proximity alone would be just as wrong in the other direction. At 92% used
    with 2% of the window left you land near 94% and never touch the wall; at
    92% with 40% left you are going to hit it. `will_exceed` separates those,
    and telling them apart is the whole reason the pace model exists.
    """
    if pct >= NEAR_LIMIT_PCT or will_exceed:
        return "alert"
    if gap > AHEAD_GAP:
        return "watch"
    return "ok"


def verdict_for(gap: float) -> Tuple[str, str, str]:
    """(verdict, consequence, tone). The consequence belongs under the headline,
    not inside it."""
    if gap > 15:
        return "ahead of pace", "on track to run out early", "critical"
    if gap > 5:
        return "slightly ahead of pace", "", "warning"
    if gap < -15:
        return "well under pace", "most of this window will expire unused", "good"
    if gap < -5:
        return "a little under pace", "", "good"
    return "on pace", "", "neutral"


# The verdict in two or three words, as an instruction rather than a
# description: what to do about the slope. Keyed on the verdict so the two can
# never disagree. "not in use" gets none: there is nothing to do about a
# window nobody is using.
NUDGES = {
    "well under pace": "Room to spare",
    "a little under pace": "Keep going",
    "on pace": "On pace",
    "slightly ahead of pace": "Ease up",
    "ahead of pace": "Slow down",
}


def nudge_for(verdict: str, key: str) -> Optional[str]:
    """The short call for a verdict, or None. A spent model-scoped window has a
    way out (the same work on another model); a spent all-models or 5-hour
    window does not, so it can only wait."""
    if verdict == "spent":
        return "Switch models" if key.startswith("weekly_scoped") else "Wait for reset"
    return NUDGES.get(verdict)


# ---------------------------------------------------------------- payload

def _fmt_reset(epoch: Optional[float]) -> Optional[str]:
    if epoch is None:
        return None
    d = _dt.datetime.fromtimestamp(epoch)
    hour = d.strftime("%-I:%M %p") if hasattr(d, "strftime") else ""
    return "%s %s" % (d.strftime("%A"), hour)


def _pct(v: float) -> str:
    """A budget figure, precise where it is small enough for a decimal to matter."""
    return ("%.0f%%" % v) if v >= 10 else ("%.1f%%" % v)


def advice_for(key: str, used: float, state: str, rate: Optional[float],
               hours_left: Optional[float], per_day: Optional[float],
               reset: Optional[str]) -> Optional[str]:
    """One sentence on what change lands this window at 100% by reset, or None.

    The budget is the headroom spread over the time that will actually be
    spent working before the reset: working hours on the work-day basis, wall
    hours on the clock. It is set beside the current rate on the same basis,
    because "keep it under 4% a working day" means nothing until you know you
    are doing 11.

    Only for windows that are not green. Advice nobody needs is noise, and it
    trains people to skip the line that matters on the day it does.

    A model-scoped window has a way out the all-models window does not: the
    same work on another model. It is offered, with its cost stated, because
    moving work off a scoped model still spends the all-models window.
    """
    scoped = key.startswith("weekly_scoped")
    if used >= 100:
        if scoped:
            return "Move work to another model until it resets%s. It still counts toward all models." % (
                (" " + reset) if reset else "")
        return None
    if state == "ok" or not hours_left or hours_left <= 0.5:
        return None
    budget_h = (100.0 - used) / hours_left
    if per_day:
        budget, unit = budget_h * per_day, "a working day"
        now = rate * per_day if rate else None
    else:
        budget, unit = budget_h, "an hour"
        now = rate
    if now is not None and now <= budget:
        return None      # already inside the budget; the verdict says ahead of pace, the maths says fine
    text = "To last until reset, keep it under %s %s" % (_pct(budget), unit)
    if now:
        text += " (the current pace is %s)" % _pct(now)
    text += "."
    if scoped:
        text += " Or move the rest to another model."
    return text


def build_window(win: Dict[str, Any], weights: Optional[Dict[str, Any]],
                 prior: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    p = win.get("projection") or {}
    series = p.get("series") or []
    if p.get("error") or len(series) < 2:
        return None
    b = pace_basis(win, weights, prior)
    used = float(win.get("used_pct") or 0)
    ws, ris = win.get("window_seconds"), win.get("resets_in_seconds")
    if not ws or ris is None:
        return None

    t0 = _parse(p.get("window_start"))
    t1 = _parse(p.get("resets_at"))
    now = _parse(p.get("now"))
    if t0 is None or t1 is None or now is None:
        return None
    # A restarted meter has its whole allowance again and only the time from
    # the restart to the reset to spend it in, so pace is measured over that
    # stretch: how much of it is gone against how much of the 100% is.
    restart = _parse(p.get("restart_at"))
    if restart is not None and not (t0 < restart <= now):
        restart = None
    d_r = b.get("d_restart", 0.0) if (b["on"] and restart is not None) else 0.0

    clock_pct = (ws - ris) / ws * 100.0
    if restart is None:
        elapsed_pct = (b["d_now"] * 100.0) if b["on"] else clock_pct
    elif b["on"]:
        elapsed_pct = (b["d_now"] - d_r) / max(1e-9, 1.0 - d_r) * 100.0
    else:
        elapsed_pct = (now - restart) / max(1.0, t1 - restart) * 100.0
    gap = used - elapsed_pct
    if used >= 100:
        # Pace is a claim about the future and a spent window has none. At 100%
        # used with 98% elapsed the gap is ~2, so verdict_for says "on pace",
        # which is arithmetically true and reads as reassurance to someone who
        # is, in fact, out. chart_state already carves out 100; so does this.
        verdict, consequence, tone = "spent", "", "critical"
    elif b["on"] and b["basis"] == "idle":
        # "Well under pace, most of this window will expire unused" is true of
        # a window nobody is using and says nothing. Pace describes a rate of
        # use; there is none.
        verdict, consequence, tone = "not in use", "", "neutral"
    else:
        verdict, consequence, tone = verdict_for(gap)

    proj_end = b["end"] if b["on"] else float(p.get("projected_end_pct") or used)
    # None means there is no basis to project from yet. The axis falls back to
    # where the window already stands while the headline says so out loud.
    pe = used if proj_end is None else proj_end
    y_max = axis_top(pe)

    observed = [[_parse(s["t"]), float(s["pct"])] for s in series if _parse(s.get("t")) is not None]
    # What the meter read before it restarted: drawn, but apart from `observed`,
    # so no reader takes it for the figure that counts now.
    earlier = ([[_parse(s["t"]), float(s["pct"])] for s in (p.get("earlier") or [])
                if _parse(s.get("t")) is not None] if restart is not None else [])

    if b["on"]:
        if restart is None:
            reference = [[t, v * 100.0] for t, v in b["curve"]]
        else:
            left = max(1e-9, 1.0 - d_r)
            reference = [[restart, 0.0]] + [[t, (v - d_r) / left * 100.0]
                                            for t, v in b["curve"] if t > restart]
        if b["slope"] is None:
            projection, exhausted = [], None
        else:
            fwd = [[t, used + b["slope"] * (v - b["d_now"])] for t, v in b["curve"] if t >= now]
            fwd.insert(0, [now, used])
            projection = fwd
            exhausted = b["exhausted"]
    else:
        reference = [[restart if restart is not None else t0, 0.0], [t1, 100.0]]
        projection = [[now, used], [t1, proj_end]]
        exhausted = _parse(p.get("exhausted_at"))

    elapsed_days = (ws - ris) / 86400.0
    total_days = ws / 86400.0
    day_of = ("day %d of %d · " % (int(elapsed_days) + 1, round(total_days))) if total_days >= 2 else ""
    if restart is None:
        kicker = "%s%.0f%% of %s elapsed" % (
            day_of, elapsed_pct, "your working time" if b["on"] else "the window")
    else:
        # The share that has elapsed is of the stretch the allowance now has to
        # last, restart to reset, and the line has to say so: "3% elapsed" on
        # day four of seven reads as a mistake otherwise.
        kicker = "%smeter back at 0%% since %s · %.0f%% of %s from then to reset elapsed" % (
            day_of, _fmt_when(restart, now), elapsed_pct,
            "your working time" if b["on"] else "the time")

    # The headline is where this window ENDS UP, because that is the question
    # being asked: will I get cut off before I am done. "a little under pace"
    # describes the slope and makes the reader do the last step themselves.
    # The slope stays, demoted to supporting evidence under the outcome.
    if used >= 100:
        headline = "nothing left until reset"
    elif proj_end is None:
        headline = "not enough history to project yet"
    elif exhausted:
        headline = "runs out around %s" % _fmt_reset(exhausted)
    elif b["on"]:
        headline = "landing near %.0f%% at reset" % b["end"]
    else:
        headline = "landing near %.0f%% at reset" % float(p.get("projected_end_pct") or used)

    bits: List[str] = []
    # "on track to run out early" under a headline reading "runs out around
    # Monday 11:38 AM" is the same sentence twice.
    if consequence and not headline.startswith("runs out"):
        bits.append(consequence)
    if used >= 100:
        # No burn rate: it describes a future this window does not have.
        pass
    elif b["on"] and b["basis"] == "idle":
        # No burn rate: 0.00% per working hour is noise. Say why past weeks,
        # which the other windows cite, are not being used here.
        bits.append("nothing used this window, so past weeks are left out of the forecast")
    elif b["on"]:
        if b["rate_per_active_hour"] is not None:
            bits.append("burning %.2f%% per working hour" % b["rate_per_active_hour"])
        # Name the source. A figure drawn mostly from past weeks must not read
        # as a measurement of this one.
        days = (b.get("prior") or {}).get("days_observed")
        # History recorded on another plan has been converted to this plan's
        # points (plan.py). Say so: the conversion is the published ratio of
        # the two allowances, not something measured.
        conv = ", converted to this plan's points" if (b.get("prior") or {}).get("converted") else ""
        if days and b["basis"] == "history":
            bits.append("projected from %.0f days of history%s" % (days, conv))
        elif days and b["basis"] == "blend":
            bits.append("this window blended with %.0f days of history%s" % (days, conv))
    else:
        bits.append("burning %.2f%% per hour" % float(p.get("rate_pct_per_hour") or 0.0))

    state = chart_state(used, gap, bool(
        (proj_end is not None and proj_end > 100) or exhausted is not None))
    if b["on"]:
        hours_left = (b.get("active_hours") or 0) * max(0.0, 1.0 - b["d_now"])
        per_day, rate = (weights or {}).get("hours_per_day"), b.get("rate_per_active_hour")
    else:
        hours_left = ris / 3600.0
        per_day, rate = None, float(p.get("rate_pct_per_hour") or 0.0) or None
    advice = advice_for(win.get("key") or "", used, state, rate, hours_left, per_day,
                        _fmt_reset(t1))

    return {
        "key": win.get("key"),
        "headline": headline,
        "advice": advice,
        "label": PANEL_LABELS.get(win.get("key"), win.get("name") or win.get("key")),
        "used_pct": used,
        "verdict": verdict,
        "nudge": nudge_for(verdict, win.get("key") or ""),
        "tone": tone,
        "state": state,
        "source": b.get("basis") if b["on"] else "clock",
        "kicker": kicker,
        "detail": " · ".join(bits),
        "basis": "workday" if b["on"] else "clock",
        "t0": round(t0, 3),
        "t1": round(t1, 3),
        "now": round(now, 3),
        "y_max": y_max,
        "over_cap": bool(proj_end is not None and proj_end > 100),
        "elapsed_pct": round(elapsed_pct, 1),
        "resets_at": win.get("resets_at"),
        "reference": _thin(reference),
        "observed": _thin(observed),
        "projection": _thin(projection),
        # Both None unless the meter restarted inside this window.
        "restart_at": round(restart, 3) if restart is not None else None,
        "earlier": _thin(earlier) if earlier else None,
    }


def build(usage: Dict[str, Any], limits: Dict[str, Any],
          keys: Sequence[str] = PANEL_KEYS,
          priors: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """The whole panel payload. Both inputs come from the server's own cache,
    so this adds no network call and no extra ingest.

    `keys` picks which windows and in what order. It defaults to the two the
    notch panel stacks; the menu bar passes MENUBAR_KEYS to get the 5-hour
    window as well."""
    if not limits or not limits.get("ok"):
        return {"ok": False, "error": (limits or {}).get("error") or "no rate-limit data",
                "windows": []}
    weights = duty_weights((usage or {}).get("by_hour"))
    by_key = {w.get("key"): w for w in (limits.get("windows") or [])}
    out = []
    for key in keys:
        w = by_key.get(key)
        if not w:
            continue
        built = build_window(w, weights, (priors or {}).get(key))
        if built:
            out.append(built)
    return {
        "ok": bool(out),
        "checked_at": limits.get("checked_at"),
        "hours_per_day": (weights or {}).get("hours_per_day"),
        "hours_label": (weights or {}).get("label"),
        "sample_days": (weights or {}).get("days"),
        "windows": out,
    }


# ---------------------------------------------------------------- daily bars

def _pct1(v: float) -> str:
    return "%.1f%%" % v


def _clock(epoch: float) -> str:
    """'7 PM', or '7:30 PM' when the minute matters. Local clock, rounded to
    the minute, so a reset at 7:59:59.6 PM reads as 8 PM, not 7 PM."""
    d = _dt.datetime.fromtimestamp(round(epoch / 60.0) * 60)
    if d.minute:
        return "%d:%02d %s" % (12 if d.hour % 12 == 0 else d.hour % 12, d.minute,
                               "AM" if d.hour < 12 else "PM")
    return _hr12(d.hour)


def _a(figure: str) -> str:
    """"a" or "an" before a figure, as it is said aloud: an 8.9%, an 11.0%."""
    return "an" if figure.startswith(("8", "11.", "18.")) else "a"


def _plan_name(plan: Optional[str]) -> Optional[str]:
    return str(plan).strip().capitalize() if plan else None


def _today_line(share: float, today: Optional[Dict[str, Any]],
                bank: Optional[float]) -> Optional[str]:
    """What today has spent against what it may spend, as one fragment."""
    if not today:
        return None
    used = float(today.get("consumed_pct") or 0.0)
    avail = today.get("available_pct")
    left = today.get("remaining_pct")
    if avail is None or left is None:
        return None
    bank = bank or 0.0
    if avail <= 0:
        return ("today: %s used, with nothing left for it, since earlier days went %s "
                "over their shares" % (_pct1(used), _pct1(-bank)))
    art = _a(_pct1(share))
    if abs(bank) < 0.05:
        allowance = "%s %s share" % (art, _pct1(share))
    elif bank > 0:
        allowance = "%s (%s %s share plus %s unspent on earlier days)" % (
            _pct1(avail), art, _pct1(share), _pct1(bank))
    else:
        allowance = "%s (%s %s share less %s overspent on earlier days)" % (
            _pct1(avail), art, _pct1(share), _pct1(-bank))
    tail = ("%s left" % _pct1(left)) if left >= 0 else ("%s over" % _pct1(-left))
    return "today: %s of %s, %s" % (_pct1(used), allowance, tail)


def daily_view(d: Optional[Dict[str, Any]],
               restart: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """The current week as seven bars, for the drop-down to draw.

    daily.build has done the arithmetic: days cut at the hour the week resets,
    a seventh of the week as each day's share, unspent share carried forward,
    and every rise split into measured and spread-evenly. This keeps only the
    current week, puts its times in epoch seconds (the burn-up chart's t0/t1
    clock, so the bars sit in the same day columns as that chart) and writes
    the sentences, so the app only draws.

    Fields: share_pct, days [{t0, t1, status, used_pct, measured_pct,
    estimated_pct, share_pct, available_pct (today only)}], today, note. None
    for a window with no daily view; {"error": ...} when building one failed.

    In a week whose meter restarted (daily.py), restart_at is set, days before
    it carry before_restart instead of a share, each later day carries its own
    share_pct, and the top-level share_pct is a full day's share since the
    restart. `restart` is the window's own restart (history.attach_restarts),
    read only for the plan change that caused it, if one did.
    """
    if not d:
        return None
    if d.get("error"):
        return {"error": d["error"]}
    weeks = d.get("weeks") or []
    wk = next((x for x in weeks if x.get("current")), None)
    if not wk:
        return None
    share = float(wk.get("day_share_pct") or d.get("allotment_pct") or 0.0)
    r_at = _parse(wk.get("restart_at"))
    days = []
    for b in wk.get("days") or []:
        t0, t1 = _parse(b.get("start")), _parse(b.get("end"))
        if t0 is None or t1 is None:
            continue
        bar = {"t0": round(t0, 3), "t1": round(t1, 3), "status": b.get("status"),
               "used_pct": b.get("consumed_pct") or 0.0,
               "measured_pct": b.get("measured_pct") or 0.0,
               "estimated_pct": b.get("estimated_pct") or 0.0}
        if b.get("before_restart"):
            bar["before_restart"] = True
        else:
            bar["share_pct"] = b.get("allotment_pct")
        if b.get("status") == "today":
            bar["available_pct"] = b.get("available_pct")
        days.append(bar)
    if not days:
        return None

    notes = []
    reset = _parse(wk.get("resets_at"))
    if reset is not None:
        hour = _clock(reset)
        if r_at is None:
            notes.append("days run %s to %s, the time the week resets, so the seven bars "
                         "add up to the week" % (hour, hour))
        else:
            notes.append("days run %s to %s, the time the week resets" % (hour, hour))
    if r_at is not None:
        when = _fmt_when(r_at)
        why = ""
        change = (restart or {}).get("plan")
        r_own = _parse((restart or {}).get("at"))
        if change and r_own is not None and abs(r_own - r_at) < 60:
            old, new = _plan_name(change.get("from")), _plan_name(change.get("to"))
            why = (", when the plan changed from %s to %s" % (old, new)) if (old and new) \
                else ", when the plan changed"
        notes.append("the meter went from %.0f%% back to 0%% %s %s%s" % (
            float(wk.get("restart_from_pct") or 0.0), "on" if " at " in when else "at",
            when, why))
        notes.append("greyed days came before that and no longer count")
        if share >= 99.995:
            # Under a day was left. "100.0% for a whole day" would describe a
            # day the week does not have.
            notes.append("the whole 100% since then is for the time left before the reset")
        else:
            notes.append("the 100%% since then is spread over the time left before the reset, "
                         "%s for a whole day" % _pct1(share))
    unsampled = sum(float(g.get("pct") or 0.0) for g in wk.get("gaps") or [])
    if unsampled >= 0.05:
        notes.append("%s of this week came while nothing was sampling, so its timing "
                     "is unknown" % _pct1(unsampled))
    past = [x for x in weeks if not x.get("current")]
    if past:
        # A week from another plan was a share of a different allowance. Once
        # any is converted (daily._week, plan.py), all are given in today's
        # points, and the note says which kind of figure it is.
        conv = any(x.get("converted") for x in past)

        def total(x):
            v = x.get("total_now_pct") if conv else None
            return float(v if v is not None else (x.get("total_pct") or 0.0))
        notes.append("%s, newest first: %s" % (
            "past weeks in this plan's points" if conv else "past weeks",
            ", ".join("%.0f%%" % total(x) for x in past)))
    return {
        "share_pct": round(share, 2),
        "days": days,
        "restart_at": round(r_at, 3) if r_at is not None else None,
        # Today's own share, which after a restart is not a seventh of the week.
        "today": _today_line(float((wk.get("today") or {}).get("allotment_pct") or share),
                             wk.get("today"), wk.get("bank_before_today_pct")),
        # A fragment like every server string: the client capitalises the start.
        "note": (notes[0] + "".join(". " + n[0].upper() + n[1:] for n in notes[1:]) + "."
                 if notes else None),
    }


# ---------------------------------------------------------------- menu bar

# The menu bar shows the 5-hour window too. The panel leaves it out because two
# stacked charts is all a notch has room for; a dropdown has room, and the 5h
# window is the one that actually interrupts an afternoon. build_window already
# knows to keep windows under MIN_WORKDAY_WINDOW on the wall clock, so nothing
# else has to change to include it.
MENUBAR_KEYS = ("session", "weekly_all", "weekly_scoped")

# Everything build_window returns except the three plotted series.
MENUBAR_FIELDS = ("key", "label", "used_pct", "headline", "advice", "verdict", "nudge", "tone",
                  "state", "source", "kicker", "detail", "basis", "resets_at",
                  "over_cap")

# The burn-up chart, for a client that draws it (the menu bar's drop-down
# since 2026-09-25; the web page that drew it first was removed 2026-11-04).
# Where a chart's landing figure stops fitting under a 0-100 axis. The label is
# about 11 pt tall and centred on its point; on a plot about 125 pt high, the
# upper half of it needs roughly 6% of the axis above the point. Below this a
# 0-100 axis holds everything.
HEADROOM_FROM = 94.0


def axis_top(landing):
    """The top of a burn-up chart's y axis, in percent: 100, or the next step
    of 25 above the landing with 8 points to spare.

    Headroom is only for a landing that would otherwise be clipped: over the
    cap, or close enough to 100 that its label runs off the top. Until
    2026-09-29 any landing above 92 got it, so a week forecast at 92.3% drew a
    0-125 axis with an empty band across the top and the chart squashed into
    the rest.
    """
    if landing is None or landing <= HEADROOM_FROM:
        return 100.0
    return max(100.0, math.ceil((landing + 8) / 25.0) * 25.0)


SERIES_FIELDS = ("t0", "t1", "now", "y_max", "elapsed_pct",
                 "reference", "observed", "projection", "restart_at", "earlier")


def _resets_in(ts: Optional[str]) -> Optional[int]:
    """Seconds from now until `ts`, floored at zero. The bar counts down between
    polls rather than asking again every second."""
    t = _parse(ts)
    if t is None:
        return None
    return max(0, int(t - _dt.datetime.now(_dt.timezone.utc).timestamp()))


_STATE_RANK = {"ok": 0, "watch": 1, "alert": 2}


def _severity(w: Dict[str, Any]) -> Tuple[int, float]:
    """How much a window deserves the bar's attention.

    Ordered the way chart_state thinks: alert outranks watch outranks ok, and
    among equals the fuller wins. The rule lives here so the icon's colour and
    the panel's colours can never disagree about which window is the problem.
    """
    return (_STATE_RANK.get(w.get("state") or "ok", 0), float(w.get("used_pct") or 0.0))


# A forecast made this early in a window is not worth interrupting anyone for.
# On the clock basis (the 5-hour window, or any window with the work-day model
# off) ten minutes in at 5% extrapolates to 150%.
ALERT_MIN_ELAPSED_PCT = 10.0


def alert_for(w: Dict[str, Any]) -> Optional[Dict[str, str]]:
    """The one notification this window currently deserves, or None.

    The server decides WHETHER an alert exists and gives it a stable id. The
    client decides whether it has already shown that id. Keeping delivery
    state out of the server means an alert raised while no client was running
    is still shown when one starts, and "once" survives a server restart.

    The id is key + window + kind, so each kind fires at most once per window
    however often the forecast wobbles back and forth across 100.

    Two kinds:

    spent     the window reached its cap.
    forecast  the window is red for any other reason: at NEAR_LIMIT_PCT or
              above, or forecast to cross 100 before it resets.

    A forecast alert is withheld while the forecast is not yet this window's
    own. With source "history" the slope comes entirely from past windows; on
    an account that usually runs out, that would fire the moment every window
    opens, which is a calendar reminder, not news. Being near the limit is a
    measurement, not a forecast, so it is never withheld.
    """
    from . import history          # local: history does not import panel
    key, used = w.get("key"), float(w.get("used_pct") or 0)
    wid = history.window_id(w.get("resets_at"))
    if not key or not wid:
        return None
    label = w.get("label") or key
    reset = _fmt_reset(_parse(w.get("resets_at")))
    tail = ("Resets %s." % reset) if reset else ""

    if used >= 100:
        return {"id": "%s|%s|spent" % (key, wid), "kind": "spent",
                "title": "%s is spent" % label,
                "body": w.get("advice") or (("Nothing left until it resets %s." % reset)
                                             if reset else "Nothing left until it resets.")}

    if w.get("state") != "alert":
        return None
    if used < NEAR_LIMIT_PCT:
        if w.get("source") == "history":
            return None
        if float(w.get("elapsed_pct") or 0) < ALERT_MIN_ELAPSED_PCT:
            return None
    headline = w.get("headline") or "close to its limit"
    return {"id": "%s|%s|forecast" % (key, wid), "kind": "forecast",
            "title": "%s: %s" % (label, headline),
            "body": ("%.0f%% used. %s %s" % (used, tail, w.get("advice") or "")).strip()}


# ---------------------------------------------------------------- sign-in

# A stale reading keeps its colours this long before the bar stops presenting
# it as live. Long enough that one failed probe after the Mac wakes (the
# network is not up yet) does not flicker the bar; short enough that nobody
# plans an afternoon on a figure from the morning. A signed-out Mac is not
# live at once: nothing will change until someone signs in.
LIVE_GRACE_SECONDS = 20 * 60
_NOT_LIVE_AT_ONCE = ("signed_out", "no_credential")


def _fmt_when(epoch: Optional[float], now: Optional[float] = None,
              dated: bool = False) -> Optional[str]:
    """"2:47 AM" today, "Thu Oct 29 at 4:50 AM" on any other day, or always
    with `dated`. Local clock."""
    if epoch is None:
        return None
    d = _dt.datetime.fromtimestamp(epoch)
    n = _dt.datetime.fromtimestamp(now) if now is not None else _dt.datetime.now()
    hm = d.strftime("%I:%M %p").lstrip("0")
    if d.date() == n.date() and not dated:
        return hm
    return "%s %d at %s" % (d.strftime("%a %b"), d.day, hm)


def _in_words(seconds: Optional[int]) -> Optional[str]:
    if seconds is None:
        return None
    if seconds >= 36 * 3600:
        return "in %d days" % round(seconds / 86400.0)
    if seconds >= 20 * 3600:
        return "in about a day"
    if seconds >= 2 * 3600:
        return "in %d hours" % round(seconds / 3600.0)
    return "within the next couple of hours" if seconds > 0 else "now"


def is_live(limits: Dict[str, Any], now: Optional[float] = None) -> bool:
    """Whether the figures on hand should still be presented as current."""
    if not limits or not limits.get("ok"):
        return False
    if not limits.get("stale"):
        return True
    if limits.get("stale_kind") in _NOT_LIVE_AT_ONCE:
        return False
    since = _parse(limits.get("stale_since"))
    now = now if now is not None else _dt.datetime.now(_dt.timezone.utc).timestamp()
    return since is not None and now - since < LIVE_GRACE_SECONDS


def stale_why(limits: Dict[str, Any], now: Optional[float] = None) -> Optional[str]:
    """One sentence on why the figures stopped updating, or None.

    The panel already said "Not live: these figures are from 4:01 PM" but never
    why. On 2026-09-30 the access token ran out at 4:02 PM and the server that
    held the port was set not to renew it and could not have found `claude` if
    it were; the drop-down stayed grey for 15 hours with no reason given.
    None while the figures are current, and None for signed out or missing,
    which signin_view already explains with a Sign in button.
    """
    if not limits or not limits.get("stale"):
        return None
    kind = limits.get("stale_kind")
    if kind in _NOT_LIVE_AT_ONCE:
        return None
    if kind == "token_expired":
        exp = _parse(((limits.get("token") or {}).get("expires_at")))
        when = _fmt_when(exp, now)
        ran_out = ("Claude Code's access token ran out %s %s" % ("on" if " at " in when else "at", when)
                   if when else "Claude Code's access token ran out")
        renewal = limits.get("stale_renewal")
        if renewal == "off":
            return ran_out + ", and the server UseMeUp is reading is set not to renew it."
        if renewal == "no_cli":
            return ran_out + ", and UseMeUp could not find the claude command to renew it."
        return ran_out + ", and renewing it has not worked yet."
    if kind == "rate_limited":
        return "Anthropic is turning away UseMeUp's checks for now, so it is waiting before it asks again."
    return "UseMeUp's last check of your limits did not go through."


def signin_view(limits: Dict[str, Any], now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """What every surface says about Claude Code's sign-in, as sentences.

    Built from rate_limits.signin_summary, which the server attaches to every
    probe of the usage endpoint. None with the status line source, which reads
    no credential, and None while the sign-in has more than
    rate_limits.SIGNIN_WARN_SECONDS to run: the state is always there for
    Settings to show, but `message` only exists when something needs doing.

    Fields: state, ends_at, ends_label, seconds_left, message, tone ("watch"
    or "alert", the panel's own words for amber and red), action.
    """
    s = (limits or {}).get("signin")
    if not s:
        return None
    now = now if now is not None else _dt.datetime.now(_dt.timezone.utc).timestamp()
    state = s.get("state")
    ends = _parse(s.get("ends_at"))
    left = s.get("seconds_left")
    if ends is not None:
        left = max(0, int(ends - now))
    out = {"state": state, "ends_at": s.get("ends_at"),
           "signin_ends_at": s.get("signin_ends_at"), "seconds_left": left,
           "ends_label": _fmt_when(ends, now, dated=True), "message": None, "tone": None,
           "action": None}

    if state == "expiring":
        out.update(tone="watch", action="Sign in again",
                   message="Claude Code's sign-in on this Mac ends %s, on %s. UseMeUp reads "
                           "your limits through it, so sign in again before then to start "
                           "a fresh one." % (_in_words(left), out["ends_label"]))
    elif state == "signed_out":
        since = _parse(limits.get("stale_since")) if limits.get("stale") else None
        figures = "UseMeUp cannot read your limits"
        if since is not None:
            w = _fmt_when(since, now)
            figures = "these figures stopped updating %s %s" % ("on" if " at " in w else "at", w)
        out.update(tone="alert", action="Sign in",
                   message="Claude Code is signed out on this Mac, so %s. Sign in to bring "
                           "them back." % figures)
    elif state == "missing":
        out.update(tone="alert", action="Sign in",
                   message="Claude Code has no sign-in saved on this Mac, and UseMeUp reads "
                           "your limits through it. Sign in once to start.")
    return out


def signin_alert(view: Optional[Dict[str, Any]],
                 now: Optional[float] = None) -> Optional[Dict[str, str]]:
    """The one notification the sign-in currently deserves, or None.

    Same contract as alert_for: the id is stable, the app shows each id once.
    The id carries the day the sign-in itself ends (signin_ends_at), so each
    sign-in warns once and lapses once, and a new sign-in (a new end date) can
    warn again. ends_at is not used for it: it switches from the sign-in's end
    to the last access token's when renewal stops, and whenever those two fall
    on different UTC days that would post "signed out" twice. With no
    sign-in saved there is no end date, and the id is fixed, so "missing" is
    said once rather than once a day. The key part, "signin", is no window's,
    so no window's on/off setting hides it. `now` is kept for callers; the id
    no longer depends on it.
    """
    if not view or not view.get("message"):
        return None
    ends = view.get("signin_ends_at") or view.get("ends_at")
    day = ends[:10] if ends else "none"
    state = view.get("state")
    if state == "expiring":
        return {"id": "signin|%s|expiring" % day, "kind": "signin",
                "title": "Claude Code's sign-in ends %s" % _in_words(view.get("seconds_left")),
                "body": "It ends %s, and UseMeUp reads your limits through it. Open UseMeUp "
                        "and click Sign in again to start a fresh one." % view.get("ends_label")}
    if state in ("signed_out", "missing"):
        return {"id": "signin|%s|%s" % (day, state), "kind": "signin",
                "title": "Claude Code is signed out",
                "body": "UseMeUp's figures have stopped updating. Open UseMeUp and click Sign "
                        "in to bring them back."}
    return None


def menubar(usage: Dict[str, Any], limits: Dict[str, Any],
            priors: Optional[Dict[str, Any]] = None,
            series: bool = False) -> Dict[str, Any]:
    """The panel payload with the chart series dropped and a worst-window pick.

    A menu bar item polls this on a timer and needs two strings and a number,
    not 149 plotted points: without reference/observed/projection the response
    falls from roughly 9 KB to under 1 KB. `worst` is resolved here so a client
    that pins one window to the bar can still colour the icon by the window that
    is actually in trouble.

    `series=True` keeps the plotted series (SERIES_FIELDS) as well, for a
    drop-down that draws the burn-up charts itself, and gives each weekly
    window its seven daily bars (daily_view). Since 2026-11-04 the drop-down
    is the only place either chart is drawn; the web page that used to hold
    the daily bars is gone.
    """
    full = build(usage, limits, keys=MENUBAR_KEYS, priors=priors)
    by_key = {w.get("key"): w for w in ((limits or {}).get("windows") or [])}
    signin = signin_view(limits)
    s_alert = signin_alert(signin)
    # Present with or without figures: a signed-out Mac that has never had a
    # good reading since the server started still needs the Sign in button.
    stale_since = (limits or {}).get("stale_since") if (limits or {}).get("stale") else None
    about = {"signin": signin, "live": is_live(limits), "stale_since": stale_since,
             "stale_label": _fmt_when(_parse(stale_since)), "stale_why": stale_why(limits)}
    if not full.get("ok"):
        out = {"ok": False, "error": full.get("error"), "windows": [], "worst": None,
               "alerts": [s_alert] if s_alert else []}
        out.update(about)
        return out
    wins, alerts = [], ([s_alert] if s_alert else [])
    for w in full.get("windows") or []:
        c = {k: w[k] for k in MENUBAR_FIELDS if k in w}
        if series:
            c.update({k: w[k] for k in SERIES_FIELDS if k in w})
            raw = by_key.get(w.get("key")) or {}
            dv = daily_view(raw.get("daily"), raw.get("restart"))
            if dv:
                c["daily"] = dv
        c["resets_in"] = _resets_in(w.get("resets_at"))
        wins.append(c)
        a = alert_for(w)
        if a:
            alerts.append(a)
    worst = max(wins, key=_severity) if wins else None
    out = {
        "ok": True,
        "checked_at": full.get("checked_at"),
        "hours_per_day": full.get("hours_per_day"),
        "hours_label": full.get("hours_label"),
        "sample_days": full.get("sample_days"),
        "worst": (worst or {}).get("key"),
        "windows": wins,
        "alerts": alerts,
    }
    out.update(about)
    return out
