#!/usr/bin/env python3
"""
plan.py - when the plan changed, and what a point from before is worth now.

No network, no credentials. One small file, written by `usemeup plan-change`:

    ~/.usemeup/plan.json
    {"changes": [{"at": "2026-12-05T16:57:20+00:00", "from": "ultra",
                  "to": "max", "factor": 2.0}]}

Why this exists. Every figure UseMeUp reads is a percentage of the plan's
allowance, and nothing in the reading says which plan. Move to a plan with half
the allowance and the same morning's work costs twice the points. The forecast
for a young window leans on what past windows cost (history.py), all of it in
the old plan's points, so after a move down it would promise half of what the
week will really take, and it would go on doing so for as long as the old
weeks outnumber the new ones.

`factor` is how many of today's points one point from before `at` is worth.
history.windows and parse_usage.api_hours multiply every earlier rise by it,
so a prior is always in the points the meter counts now.

Where the factor comes from. Anthropic states each plan's weekly allowance as
a multiple of Pro's (WEEKLY_X), and the factor is the ratio of the two. That
is the published ratio and not a measurement: the meter cannot be read in
absolute units, so it cannot be checked from here. A change this file does not
record converts nothing, which is the behaviour before 2026-12-05.

Only weekly windows are converted. The 5-hour window is forecast from its own
few hours and never from history, and its allowance moves by a different
multiple (Ultra has no 5-hour limit at all).
"""
import datetime
import json
import os
import tempfile

from . import config

PATH = os.path.join(config.DB_DIR, "plan.json")

# Weekly usage as a multiple of the Pro plan's, from Anthropic's help centre
# on 2026-12-05: "The Max plan includes five times the Pro plan's usage every
# five hours and every week", and "Ultra includes 10 times the Pro plan's
# usage every week". Ultra is the plan that was called Max 20x until late
# October 2026.
WEEKLY_X = {"pro": 1.0, "max": 5.0, "ultra": 10.0}

_ALIASES = {"max5x": "max", "5x": "max", "max20x": "ultra", "20x": "ultra"}


def name(plan):
    """A plan as WEEKLY_X spells it, or None: "Max 20x" -> "ultra"."""
    if not plan:
        return None
    key = "".join(str(plan).lower().replace("plan", "").split())
    key = _ALIASES.get(key, key)
    return key if key in WEEKLY_X else None


def factor(old, new):
    """Today's points per point recorded on `old`, now that the plan is `new`."""
    a, b = name(old), name(new)
    if not a or not b:
        raise ValueError("unknown plan %r; known plans: %s"
                         % (old if not a else new, ", ".join(sorted(WEEKLY_X))))
    return WEEKLY_X[a] / WEEKLY_X[b]


def _parse(ts):
    try:
        t = datetime.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return t.replace(tzinfo=datetime.timezone.utc) if t.tzinfo is None else t


def load(path=None):
    """Recorded changes, oldest first: [{at (datetime), factor, from, to}].

    No file, an unreadable file or a bad entry is no change, never an error:
    the forecast then runs unconverted, as it did before this file existed.
    """
    try:
        with open(path or PATH) as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return []
    out = []
    for c in (raw.get("changes") if isinstance(raw, dict) else None) or []:
        if not isinstance(c, dict):
            continue
        at = _parse(c.get("at"))
        try:
            k = float(c.get("factor"))
        except (TypeError, ValueError):
            continue
        if at is None or not k > 0:
            continue
        out.append({"at": at, "factor": k, "from": c.get("from"), "to": c.get("to")})
    out.sort(key=lambda c: c["at"])
    return out


def scale(changes):
    """A function of time: what a point recorded then is worth today.

    None when nothing was ever recorded, so a caller can skip the arithmetic.
    Changes compound: a point from before two changes is multiplied by both.
    """
    steps = sorted((c["at"], float(c["factor"])) for c in changes or [])
    if not steps:
        return None

    def at(t):
        k = 1.0
        for when, f in steps:
            if t < when:
                k *= f
        return k
    return at


# Recording the same change twice replaces it. Two changes this close together
# are one change entered twice, not two plans in a minute.
SAME_CHANGE_S = 60


def record(old, new, at, factor_override=None, path=None):
    """Write one change to the file and return it as load() would."""
    when = at if isinstance(at, datetime.datetime) else _parse(at)
    if when is None:
        raise ValueError("unreadable time %r" % (at,))
    if when.tzinfo is None:
        when = when.replace(tzinfo=datetime.timezone.utc)
    k = float(factor_override) if factor_override is not None else factor(old, new)
    if not k > 0:
        raise ValueError("the factor has to be above zero")
    path = path or PATH
    kept = [c for c in load(path)
            if abs((c["at"] - when).total_seconds()) > SAME_CHANGE_S]
    entry = {"at": when, "factor": k, "from": name(old) or old, "to": name(new) or new}
    kept.append(entry)
    kept.sort(key=lambda c: c["at"])
    body = {"changes": [{"at": c["at"].isoformat(), "from": c["from"], "to": c["to"],
                         "factor": c["factor"]} for c in kept]}
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".plan-", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(body, f, indent=2)
            f.write("\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return entry
