#!/usr/bin/env python3
"""
history.py - what a typical rate-limit window looks like on this account.

No network, no credentials. Arithmetic over the utilization samples store.py
has already recorded.

Why this exists. pace_basis projects where a window lands by measuring that
window's own slope, which works in the middle of a window and fails at both
ends. A few hours after a reset there is almost no working time on the clock,
so the measured slope is either noise (21% spent across 0.2% of the week's
working hours reads as 8,652% per window) or, once the guard rejects that as
too thin, zero. Zero is the worst answer available: it tells someone who has
been working all morning that they will finish the week exactly where they
stand, which is how a window at 21% on day one claimed it would land at 21%.

The account has history. Earlier windows rose at some rate and ended somewhere,
and that is a far better guess for a nearly empty window than either the noise
or the zero. This module measures it, and pace_basis leans on it until the
window has enough of its own evidence to stand up.

Two things to know about the measurement:

Reset jitter. `resets_at` carries sub-second jitter on every reading and the
jitter crosses minute boundaries, so the same week appears as both
"...T23:59" and "...T00:00". Grouping on the raw value turned two real weekly
windows into 2,217 of them and double-counted the consumption inside them.
Windows are bucketed to WINDOW_BUCKET_S instead.

Censoring. A window that reaches 100% stops rising, so the demand that would
have gone past the cap is invisible. Every figure here is therefore a floor on
real consumption, never an overstatement. For a projection whose job is to warn
about running out, erring low is the safe direction.

Two more, found on 2026-12-05, the day the account moved from Ultra to Max:

Restarts. A meter can go back to zero inside its window, with the reset time
unchanged. It did on 2026-10-06 (97 to 0), on 2026-11-24 (94 to 0) and at the
plan change (22 to 0). `restarts` finds those moments. Everything that reads a
window as "opened at 0, has been rising since" has to start from the restart
instead: the pace line, the slope, the daily shares.

Units. A point is a share of the plan's allowance, so the same work costs twice
the points on a plan with half the allowance. History recorded before a plan
change is in the old plan's points. `windows` takes a `scale` (plan.scale) and
converts each rise as it is summed, so a prior never mixes the two.
"""
import datetime

# Reset timestamps wobble by seconds on every reading. Ten minutes is far wider
# than the observed jitter and far narrower than any real window.
WINDOW_BUCKET_S = 600

# Below this there is not enough observation to claim a rate at all.
MIN_DAYS_OBSERVED = 1.5

# A reading this far below the one before it, inside the same window, is the
# meter starting over. In 53,156 samples over three months the figure never
# fell inside a window by any smaller amount, and the three real restarts fell
# by 22, 94 and 97. Two points keeps a one-point rounding wobble from ever
# counting, should the endpoint start producing one.
RESTART_MIN_FALL = 2.0


def _parse(ts):
    if not ts:
        return None
    try:
        d = datetime.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=datetime.timezone.utc)
    except Exception:
        return None


def window_id(resets_at):
    """A stable id for the window a sample belongs to, jitter removed."""
    t = _parse(resets_at)
    if t is None:
        return None
    return int(round(t.timestamp() / WINDOW_BUCKET_S))


# Two consecutive readings are inside the same window when their reset
# timestamps agree to well within a window length. Sub-second jitter passes;
# the nearest real boundary is the 5-hour window, 18,000s away.
SAME_WINDOW_TOLERANCE_S = 120


def same_window(a, b):
    """Are these two reset timestamps the same window?

    Deliberately a tolerance and not window_id(). Bucketing is right for sorting
    many samples into groups, but for comparing two readings it can split a pair
    that straddles a bucket edge, which a tolerance never does. Two jobs, two
    primitives, one module so they cannot drift apart.
    """
    ta, tb = _parse(a), _parse(b)
    if ta is None or tb is None:
        return False
    return abs((ta - tb).total_seconds()) < SAME_WINDOW_TOLERANCE_S


def restarts(samples):
    """Every time one key's meter went back down inside a window, oldest first.

    Each is {at, before, from_pct, to_pct, window}: `at` is the first reading
    of the restarted meter, `before` the last reading of the old one, so the
    restart itself happened between the two (five minutes apart while the
    sampler runs). A fall across a real reset is not one: the reset time moves.
    """
    rows = []
    for s in samples or []:
        t, pct = _parse(s.get("ts")), s.get("used_pct")
        if t is not None and pct is not None:
            rows.append((t, float(pct), s.get("resets_at")))
    rows.sort(key=lambda r: r[0])
    out, prev = [], None
    for t, pct, ra in rows:
        if prev is not None:
            pt, pp, pra = prev
            if pp - pct >= RESTART_MIN_FALL and same_window(pra, ra):
                out.append({"at": t, "before": pt, "from_pct": pp, "to_pct": pct,
                            "window": window_id(ra)})
        prev = (t, pct, ra)
    return out


def last_restart(samples, resets_at):
    """The most recent restart inside the window that resets at `resets_at`."""
    wid = window_id(resets_at)
    if wid is None:
        return None
    hits = [r for r in restarts(samples) if r["window"] == wid]
    return hits[-1] if hits else None


# A plan change and the restart it caused are the same event seen twice. The
# record carries the restart's own time when it is written by `usemeup
# plan-change`; half an hour allows for one written by hand.
PLAN_CHANGE_NEAR_S = 1800


def attach_restarts(wins, sample_reader, plan_changes=None, now=None):
    """Give each window its `restart`, or None. sample_reader(key, since) -> samples.

    {at, before, from_pct, plan}: the times as ISO strings, and `plan` the
    plan change that happened with it ({from, to, factor}) when there was one.
    """
    now = now or datetime.datetime.now(datetime.timezone.utc)
    for w in wins or []:
        w["restart"] = None
        secs, ra = w.get("window_seconds"), w.get("resets_at")
        if not secs or not ra:
            continue
        since = (now - datetime.timedelta(seconds=secs + 3600)).isoformat()
        try:
            r = last_restart(sample_reader(w.get("key"), since), ra)
        except Exception:
            r = None
        if not r or r["at"] > now:
            continue
        change = None
        for c in plan_changes or []:
            if abs((c["at"] - r["at"]).total_seconds()) <= PLAN_CHANGE_NEAR_S:
                change = {"from": c.get("from"), "to": c.get("to"), "factor": c.get("factor")}
        w["restart"] = {"at": r["at"].isoformat(), "before": r["before"].isoformat(),
                        "from_pct": r["from_pct"], "plan": change}
    return wins


def windows(samples, scale=None):
    """Group one key's samples into real windows.

    Returns a list of dicts ordered by start, each with:
      id, t0, t1            first and last sample seen inside the window
      peak                  the highest utilisation reached
      rise                  points gained, summing only increases
      sampled_seconds       wall time actually covered by samples
      converted             some of the rise was recorded on another plan and
                            has been converted to this one's points

    `scale(t)` is what a point recorded at `t` is worth in today's points
    (plan.scale). Without it every point counts as one.
    """
    by_id = {}
    for s in samples:
        wid = window_id(s.get("resets_at"))
        t = _parse(s.get("ts"))
        pct = s.get("used_pct")
        if wid is None or t is None or pct is None:
            continue
        pct = float(pct)
        w = by_id.get(wid)
        if w is None:
            by_id[wid] = {"id": wid, "t0": t, "t1": t, "peak": pct,
                          "rise": 0.0, "converted": False, "_prev": pct}
            continue
        if pct > w["_prev"]:
            k = scale(t) if scale else 1.0
            w["rise"] += (pct - w["_prev"]) * k
            if abs(k - 1.0) > 1e-9:
                w["converted"] = True
        w["_prev"] = pct
        w["t1"] = t
        w["peak"] = max(w["peak"], pct)

    out = []
    for w in by_id.values():
        w.pop("_prev", None)
        w["sampled_seconds"] = (w["t1"] - w["t0"]).total_seconds()
        out.append(w)
    out.sort(key=lambda w: w["t0"])
    return out


def typical_full_window(samples, window_seconds, exclude_id=None, scale=None):
    """How much a full window of this length usually consumes.

    The answer is in the same units pace_basis calls slope: points per complete
    window, where duty runs 0 to 1 across the window. Measured as the observed
    consumption rate per day, scaled to the window's length, which needs far
    less history than waiting for whole windows to complete and is not censored
    by the ones that hit the cap mid-week.

    `exclude_id` drops the window being projected, so a window never helps
    predict itself. `scale` converts points recorded on an earlier plan (see
    `windows`); `converted` in the answer says whether any were.

    Returns None when there is too little history to say anything. None means
    "no opinion" and the caller must say so rather than substitute a number.
    """
    if not samples or not window_seconds:
        return None
    ws = [w for w in windows(samples, scale) if w["id"] != exclude_id]
    if not ws:
        return None

    rise = sum(w["rise"] for w in ws)
    # Wall time covered, summed per window so gaps between windows and the
    # excluded current one do not inflate the denominator.
    seconds = sum(w["sampled_seconds"] for w in ws)
    days = seconds / 86400.0
    if days < MIN_DAYS_OBSERVED or rise <= 0:
        return None

    per_day = rise / days
    # The most recent window apart from the one being projected. The average
    # above describes every week on record equally, so it cannot see a habit
    # that just stopped: a model nobody has touched for a whole week still
    # averages out to "you usually run out". pace_basis reads these two to
    # notice that, and `last_coverage` keeps a window the sampler only caught
    # the tail of from passing as a quiet week.
    last = ws[-1]
    return {
        "expected_end": per_day * (window_seconds / 86400.0),
        "per_day": per_day,
        "days_observed": days,
        "windows_seen": len(ws),
        "capped_windows": sum(1 for w in ws if w["peak"] >= 100),
        "converted": any(w["converted"] for w in ws),
        "last_rise": last["rise"],
        "last_coverage": min(1.0, last["sampled_seconds"] / float(window_seconds)),
    }


def priors(samples_by_key, window_seconds_by_key, current_ids=None, scales=None):
    """{key: typical_full_window(...)} for every key with usable history.

    `scales` is {key: scale} for the keys whose old points need converting."""
    current_ids = current_ids or {}
    scales = scales or {}
    out = {}
    for key, samples in (samples_by_key or {}).items():
        ws = window_seconds_by_key.get(key)
        if not ws:
            continue
        t = typical_full_window(samples, ws, exclude_id=current_ids.get(key),
                                scale=scales.get(key))
        if t:
            out[key] = t
    return out
