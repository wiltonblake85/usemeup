#!/usr/bin/env python3
"""
daily.py - the weekly rate-limit window as seven daily buckets.

No network, no credentials. Pure arithmetic over the utilization samples that
store.py has recorded, plus the current reading.

The API reports one cumulative figure for the week. There is no daily allowance
on Anthropic's side; this module defines one as a convention so a week can be
read the way people actually plan it:

  allotment   one seventh of the window (14.29%) per day
  day         a 24 hour bucket ending at the same clock time the week resets,
              so the seven buckets sum exactly to the weekly figure and the
              last one ends at reset
  consumed    how much the cumulative figure rose during that bucket
  bank        allotment not spent on earlier days, carried forward, or the
              deficit when earlier days overspent

How a rise is attributed. Two samples taken close together (within
MEASURED_MAX_S) put their rise squarely in one moment, so that share is
"measured". A rise across a longer gap (the server was not running, or a probe
failed) is real usage but its timing is not known. It is spread evenly across the
gap, reported separately as "estimated", and the gap itself is returned so the
chart can bracket those days and say how much accrued with unknown timing.

Why evenly and not by some proxy. An earlier version placed gap usage by the
token volume in the local transcript index. Cloud sessions leave no transcripts
on this machine, so that proxy is blind to exactly the work it was meant to
locate, and it manufactured a confident-looking daily split that was wrong.
An even spread claims nothing about timing; the bracket makes that explicit.

The cumulative figure is reported in whole percent, so a day below 1% of the
week reads as 0.

When the meter restarts inside the week. Anthropic sometimes sets a weekly
figure back to zero before its reset (2026-10-06, 2026-11-24), and a plan
change does the same (2026-12-05). From that moment the whole allowance is
available again and only the time to the reset is left to spend it in, so:

  days before  keep what they consumed, marked `before_restart`. That was
               another meter; it no longer counts and is never banked.
  shares       the 100% since the restart, spread by time over what is left of
               the week. The restart's own day gets the part of a day that was
               left, later days a full day's share (`day_share_pct`).
  bank         starts again at zero on the restart.

Until 2026-12-05 a restart was read as "nothing happened": the days before it
kept banking unspent share against a meter that had already forgotten them.
"""
import datetime

from . import history

DAY_S = 86400
WEEK_DAYS = 7
ALLOTMENT_PCT = 100.0 / WEEK_DAYS
MEASURED_MAX_S = 20 * 60   # samples this close together count as a direct measurement
WEEKS_KEPT = 5             # current week plus up to four prior ones


def _parse(ts):
    try:
        t = datetime.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return t.replace(tzinfo=datetime.timezone.utc) if t.tzinfo is None else t


def _minute(t):
    """Group key for a reset time: reset timestamps drift by milliseconds between probes."""
    return int(round(t.timestamp() / 60.0))


def _overlap(a0, a1, b0, b1):
    return max(0.0, (min(a1, b1) - max(a0, b0)).total_seconds())


def _split(delta, t0, t1, buckets):
    """Spread a rise over [t0, t1] across the buckets it overlaps, by time."""
    hits = [(i, _overlap(t0, t1, b0, b1)) for i, (b0, b1) in enumerate(buckets)]
    hits = [(i, s) for i, s in hits if s > 0]
    if not hits:
        return []
    if len(hits) == 1:
        return [(hits[0][0], delta)]
    span = float(sum(s for _, s in hits))
    return [(i, delta * s / span) for i, s in hits]


def _week(reset, readings, now, current, scale=None):
    """One window instance as seven buckets. readings: sorted [(t, pct)].

    `scale(t)` is what a point recorded at `t` is worth in today's points
    (plan.scale). The bars are never converted, they show what the meter read;
    only `total_now_pct` is, so a week from another plan can be set beside
    this one."""
    start = reset - datetime.timedelta(days=WEEK_DAYS)
    buckets = [(start + datetime.timedelta(days=i), start + datetime.timedelta(days=i + 1))
               for i in range(WEEK_DAYS)]
    measured = [0.0] * WEEK_DAYS
    estimated = [0.0] * WEEK_DAYS
    old_measured = [0.0] * WEEK_DAYS     # the same two, on a meter since restarted
    old_estimated = [0.0] * WEEK_DAYS
    gaps = []
    covered_s = 0.0
    restart = restart_from = None
    total_now = 0.0                      # every rise, in today's points

    prev_t, prev_p = start, 0.0          # the window opened at 0% by definition
    for t, p in readings:
        if t <= prev_t:
            continue
        if prev_p - p >= history.RESTART_MIN_FALL:
            # The meter went back down with the reset time unchanged: it has
            # started over. Everything counted so far belongs to the old one.
            for i in range(WEEK_DAYS):
                old_measured[i] += measured[i]
                old_estimated[i] += estimated[i]
                measured[i] = estimated[i] = 0.0
            gaps = []                    # their usage is on the old meter too
            restart, restart_from = t, prev_p
        delta = max(0.0, p - prev_p)     # otherwise the figure never falls inside one window
        gap_s = (t - prev_t).total_seconds()
        direct = gap_s <= MEASURED_MAX_S
        if direct:
            covered_s += gap_s
        else:
            gaps.append({"start": prev_t.isoformat(), "end": t.isoformat(),
                         "seconds": int(gap_s), "pct": round(delta, 2)})
        if delta > 0:
            total_now += delta * (scale(t) if scale else 1.0)
            for i, share in _split(delta, prev_t, t, buckets):
                (measured if direct else estimated)[i] += share
        prev_t, prev_p = t, p

    end_seen = min(now, reset)
    elapsed_s = max(1.0, (end_seen - start).total_seconds())
    # Each day's share. Normally a seventh of the week. After a restart, the
    # 100% since then spread by time over what is left, so the shares from the
    # restart to the reset still add up to the whole allowance.
    left_s = (reset - restart).total_seconds() if restart is not None else 0.0
    if restart is not None and left_s > 0:
        shares = [100.0 * _overlap(restart, reset, b0, b1) / left_s for b0, b1 in buckets]
        day_share = min(100.0, 100.0 * DAY_S / left_s)
    else:
        restart = restart_from = None
        shares = [ALLOTMENT_PCT] * WEEK_DAYS
        day_share = ALLOTMENT_PCT
    days = []
    bank = 0.0                            # allotment carried in from completed days
    bank_before_today = None
    for i, (b0, b1) in enumerate(buckets):
        before = restart is not None and b1 <= restart
        if before:
            m, e = old_measured[i], old_estimated[i]
            share = ALLOTMENT_PCT         # what the day had, on the meter it was on
        else:
            m, e = measured[i], estimated[i]
            share = shares[i]
        consumed = m + e
        if b1 <= now:
            status = "past"
        elif b0 <= now:
            status = "today"
        else:
            status = "future"
        d = {
            "start": b0.isoformat(), "end": b1.isoformat(), "status": status,
            "consumed_pct": round(consumed, 2),
            "measured_pct": round(m, 2),
            "estimated_pct": round(e, 2),
            "allotment_pct": round(share, 2),
            "over_pct": round(consumed - share, 2) if status != "future" else None,
        }
        if before:
            d["before_restart"] = True
        elif restart is not None and b0 < restart:
            # The restart's own day: this much of it was on the old meter.
            d["earlier_pct"] = round(old_measured[i] + old_estimated[i], 2)
        if before:
            pass                          # another meter: nothing to carry forward
        elif status == "past":
            bank += share - consumed
            d["bank_after_pct"] = round(bank, 2)
        elif status == "today":
            bank_before_today = bank
            d["available_pct"] = round(share + bank, 2)
            d["remaining_pct"] = round(share + bank - consumed, 2)
        days.append(d)

    since = sum(measured) + sum(estimated)
    total = since + sum(old_measured) + sum(old_estimated)
    today = next((d for d in days if d["status"] == "today"), None)
    return {
        "current": current,
        "window_start": start.isoformat(),
        "resets_at": reset.isoformat(),
        "days": days,
        "gaps": [g for g in gaps if g["pct"] > 0],   # only gaps in which usage accrued
        "restart_at": restart.isoformat() if restart is not None else None,
        "restart_from_pct": round(restart_from, 2) if restart is not None else None,
        "since_restart_pct": round(since, 2) if restart is not None else None,
        "day_share_pct": round(day_share, 2),
        "total_pct": round(total, 2),
        "total_now_pct": round(total_now, 2),
        "converted": abs(total_now - total) > 0.005,
        "measured_share": round((sum(measured) + sum(old_measured)) / total, 3) if total > 0 else None,
        "coverage": round(min(1.0, covered_s / elapsed_s), 3),
        "readings": len(readings),
        "today": today,
        "bank_before_today_pct": round(bank_before_today, 2) if bank_before_today is not None else None,
    }


def build(window, samples, now=None, scale=None):
    """Daily buckets for one weekly window, or None when it is not a 7-day window.

    window:  dict with key, used_pct, window_seconds, resets_at
    samples: [{ts, used_pct, resets_at}] any order, same window key
    scale:   plan.scale(...), or None when the plan never changed
    """
    if not window or window.get("window_seconds") != WEEK_DAYS * DAY_S:
        return None
    now = now or datetime.datetime.now(datetime.timezone.utc)
    cur_reset = _parse(window.get("resets_at"))
    if not cur_reset or window.get("used_pct") is None:
        return None

    groups = {}
    for s in samples or []:
        t, r = _parse(s.get("ts")), _parse(s.get("resets_at"))
        if not t or not r or t > now:
            continue
        groups.setdefault(_minute(r), (r, []))[1].append((t, float(s.get("used_pct") or 0)))
    cur_key = _minute(cur_reset)
    groups.setdefault(cur_key, (cur_reset, []))[1].append((now, float(window["used_pct"])))

    weeks = []
    for key in sorted(groups, reverse=True):
        reset, readings = groups[key]
        if key > cur_key:
            continue                      # a future reset makes no sense; skip it
        readings.sort()
        weeks.append(_week(reset, readings, now, current=(key == cur_key), scale=scale))
        if len(weeks) >= WEEKS_KEPT:
            break

    first = min((_parse(s.get("ts")) for s in samples or [] if _parse(s.get("ts"))), default=None)
    return {
        "allotment_pct": round(ALLOTMENT_PCT, 2),
        "measured_max_seconds": MEASURED_MAX_S,
        "sampling_since": first.isoformat() if first else None,
        "weeks": weeks,
    }


def attach(windows, sample_reader, now=None, scale=None):
    """Attach daily buckets to each weekly window. sample_reader(key, since) -> samples."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    since = (now - datetime.timedelta(days=WEEK_DAYS * WEEKS_KEPT)).isoformat()
    for w in windows or []:
        if w.get("window_seconds") != WEEK_DAYS * DAY_S:
            continue
        try:
            w["daily"] = build(w, sample_reader(w.get("key"), since), now, scale)
        except Exception as e:
            w["daily"] = {"error": "%s: %s" % (type(e).__name__, e)}
    return windows
