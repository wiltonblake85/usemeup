"""A meter that restarts inside its week, and a change of plan.

Both arrived together on 2026-12-05, when the account moved from Ultra to Max:
the all-models week read 22%, then 0%, with the same reset time, and every
point after that was a share of half the allowance. Until then nothing here
knew a figure could fall inside a window. The panel said "landing near 4% at
reset" on a week that had just restarted, and banked three days of unspent
share against a meter that no longer remembered them.

The fixture is that week: a Tuesday 00:00 UTC reset, 22% by Saturday 16:52,
0% at 16:57, 4% forty minutes later.
"""
import datetime as dt
import json

import pytest

from usemeup import burn, cli, daily, history, panel, plan, store

UTC = dt.timezone.utc
RESET = dt.datetime(2026, 12, 9, 0, 0, tzinfo=UTC)
START = RESET - dt.timedelta(days=7)
WEEK_S = 7 * 86400
RESTART = dt.datetime(2026, 12, 5, 16, 57, 20, tzinfo=UTC)
LAST_OLD = RESTART - dt.timedelta(minutes=5)
NOW = RESTART + dt.timedelta(minutes=40)
PREV_RESET = START


def _s(t, pct, reset=RESET):
    return {"ts": t.isoformat(), "used_pct": pct, "resets_at": reset.isoformat()}


def _week():
    """Every ten minutes up to 22 just before the restart, then 0 rising to 4."""
    out, t = [], START + dt.timedelta(minutes=10)
    span = (LAST_OLD - START).total_seconds()
    while t < LAST_OLD:
        out.append(_s(t, float(int(22 * (t - START).total_seconds() / span))))
        t += dt.timedelta(minutes=10)
    out.append(_s(LAST_OLD, 22.0))
    for k in range(0, 9):
        out.append(_s(RESTART + dt.timedelta(minutes=5 * k), float(k // 2)))
    return out


def _window(used=4.0, now=NOW):
    return {"key": "weekly_all", "used_pct": used, "window_seconds": WEEK_S,
            "resets_at": RESET.isoformat(),
            "resets_in_seconds": int((RESET - now).total_seconds())}


def _reader(samples):
    return lambda key, since: [s for s in samples if s["ts"] >= since]


def _built(now=NOW, changes=None, used=4.0):
    """The window as the server leaves it: restart, projection and days attached."""
    w, samples = _window(used, now), _week()
    history.attach_restarts([w], _reader(samples), changes, now=now)
    w["projection"] = burn.project(w, samples, now=now)
    w["daily"] = daily.build(w, samples, now=now)
    return w


# ------------------------------------------------------------ finding restarts

def test_a_fall_inside_one_window_is_a_restart():
    found = history.restarts(_week())
    assert len(found) == 1
    r = found[0]
    assert r["at"] == RESTART and r["before"] == LAST_OLD
    assert r["from_pct"] == 22.0 and r["to_pct"] == 0.0
    assert r["window"] == history.window_id(RESET.isoformat())


def test_a_real_reset_is_not_a_restart():
    """The figure falls at every weekly reset. The reset time moves with it."""
    samples = [_s(START - dt.timedelta(minutes=10), 80.0, PREV_RESET),
               _s(START + dt.timedelta(minutes=10), 0.0, RESET)]
    assert history.restarts(samples) == []


def test_reset_jitter_does_not_hide_a_restart():
    """The reset timestamp wobbles across midnight between two readings."""
    samples = [_s(LAST_OLD, 22.0, RESET - dt.timedelta(seconds=0.4)), _s(RESTART, 0.0, RESET)]
    assert len(history.restarts(samples)) == 1


def test_a_one_point_wobble_is_not_a_restart():
    samples = [_s(LAST_OLD, 22.0), _s(RESTART, 21.0)]
    assert history.restarts(samples) == []


def test_last_restart_is_for_the_window_asked_about():
    samples = _week()
    assert history.last_restart(samples, RESET.isoformat())["at"] == RESTART
    assert history.last_restart(samples, (RESET + dt.timedelta(days=7)).isoformat()) is None
    assert history.last_restart(samples, None) is None


def test_each_window_is_given_its_restart_or_none():
    w = _window()
    quiet = dict(_window(), key="weekly_scoped")
    samples = _week()
    history.attach_restarts(
        [w, quiet], lambda key, since: samples if key == "weekly_all" else [], now=NOW)
    assert w["restart"] == {"at": RESTART.isoformat(), "before": LAST_OLD.isoformat(),
                            "from_pct": 22.0, "plan": None}
    assert quiet["restart"] is None


def test_a_recorded_plan_change_is_tied_to_its_restart():
    w = _window()
    change = {"at": RESTART, "factor": 2.0, "from": "ultra", "to": "max"}
    history.attach_restarts([w], _reader(_week()), [change], now=NOW)
    assert w["restart"]["plan"] == {"from": "ultra", "to": "max", "factor": 2.0}
    # A change on another day is some other event.
    other = dict(change, at=RESTART - dt.timedelta(days=2))
    history.attach_restarts([w], _reader(_week()), [other], now=NOW)
    assert w["restart"]["plan"] is None


# ------------------------------------------------------------------- the plan

def test_the_factor_is_the_ratio_of_the_weekly_allowances():
    assert plan.factor("ultra", "max") == 2.0
    assert plan.factor("max", "ultra") == 0.5
    assert plan.factor("pro", "max") == 0.2
    assert plan.factor("Max 20x", "Max plan") == 2.0      # Ultra's old name
    with pytest.raises(ValueError):
        plan.factor("ultra", "enterprise")


def test_a_change_is_written_and_read_back(tmp_path):
    path = str(tmp_path / "plan.json")
    assert plan.load(path) == []
    plan.record("ultra", "max", RESTART, path=path)
    got = plan.load(path)
    assert got == [{"at": RESTART, "factor": 2.0, "from": "ultra", "to": "max"}]
    # Entered twice is one change, not two that compound to four.
    plan.record("ultra", "max", RESTART + dt.timedelta(seconds=20), path=path)
    assert len(plan.load(path)) == 1
    assert json.load(open(path))["changes"][0]["factor"] == 2.0


def test_an_unknown_plan_needs_its_factor_spelled_out(tmp_path):
    path = str(tmp_path / "plan.json")
    with pytest.raises(ValueError):
        plan.record("team", "max", RESTART, path=path)
    c = plan.record("team", "max", RESTART, factor_override=1.25, path=path)
    assert c["factor"] == 1.25 and c["from"] == "team"


def test_a_bad_file_is_no_change_not_an_error(tmp_path):
    path = tmp_path / "plan.json"
    path.write_text("{not json")
    assert plan.load(str(path)) == []
    path.write_text(json.dumps({"changes": [{"at": "never", "factor": 2}, {"factor": 0},
                                            "x", {"at": RESTART.isoformat(), "factor": -1}]}))
    assert plan.load(str(path)) == []


def test_scale_converts_only_what_came_before_and_compounds():
    assert plan.scale([]) is None
    one = plan.scale([{"at": RESTART, "factor": 2.0}])
    assert one(RESTART - dt.timedelta(seconds=1)) == 2.0
    assert one(RESTART) == 1.0
    two = plan.scale([{"at": RESTART, "factor": 2.0},
                      {"at": RESTART + dt.timedelta(days=30), "factor": 0.5}])
    assert two(RESTART - dt.timedelta(days=1)) == 1.0     # down, then back up
    assert two(RESTART + dt.timedelta(days=1)) == 0.5


def test_history_from_the_old_plan_is_counted_in_todays_points():
    """40 points over 4 days on a plan with twice the allowance is 80 here, so
    a week that used to cost 70 is expected to cost 140."""
    base = RESTART - dt.timedelta(days=20)
    r1 = (base + dt.timedelta(days=7)).isoformat()
    samples = [{"ts": (base + dt.timedelta(hours=h)).isoformat(),
                "used_pct": h / 96.0 * 40.0, "resets_at": r1} for h in range(0, 97, 12)]
    plain = history.typical_full_window(samples, WEEK_S)
    conv = history.typical_full_window(samples, WEEK_S,
                                       scale=plan.scale([{"at": RESTART, "factor": 2.0}]))
    assert abs(plain["expected_end"] - 70.0) < 0.1 and plain["converted"] is False
    assert abs(conv["expected_end"] - 140.0) < 0.2 and conv["converted"] is True
    assert abs(conv["last_rise"] - 80.0) < 0.01


def test_priors_convert_only_the_keys_given_a_scale():
    base = RESTART - dt.timedelta(days=20)
    r1 = (base + dt.timedelta(days=7)).isoformat()
    samples = [{"ts": (base + dt.timedelta(hours=h)).isoformat(),
                "used_pct": h / 96.0 * 40.0, "resets_at": r1} for h in range(0, 97, 12)]
    sc = plan.scale([{"at": RESTART, "factor": 2.0}])
    out = history.priors({"weekly_all": samples, "session": samples},
                         {"weekly_all": WEEK_S, "session": 5 * 3600}, scales={"weekly_all": sc})
    assert out["weekly_all"]["converted"] and not out["session"]["converted"]


# ------------------------------------------------------------ the projection

def test_the_projection_is_measured_from_the_restart():
    w = _window()
    history.attach_restarts([w], _reader(_week()), now=NOW)
    p = burn.project(w, _week(), now=NOW)
    assert p["restart_at"] == RESTART.isoformat()
    # The line that counts starts at the restart, at zero.
    assert p["series"][0] == {"t": RESTART.isoformat(), "pct": 0.0}
    assert all(x["t"] >= RESTART.isoformat() for x in p["series"])
    assert p["series"][-1]["pct"] == 4.0
    # What the old meter read is kept, apart: window start to its last reading.
    assert p["earlier"][0] == {"t": (NOW - dt.timedelta(seconds=WEEK_S - w["resets_in_seconds"])).isoformat(), "pct": 0.0}
    assert p["earlier"][-1] == {"t": LAST_OLD.isoformat(), "pct": 22.0}
    assert all(x["t"] < RESTART.isoformat() for x in p["earlier"])


def test_one_reading_after_a_restart_averages_over_the_time_since_it():
    """Not over the four days before, which belong to another meter."""
    w = _window(used=3.0)
    w["restart"] = {"at": RESTART.isoformat(), "before": LAST_OLD.isoformat(), "from_pct": 22.0}
    p = burn.project(w, [], now=NOW)
    assert p["basis"] == "average"
    assert abs(p["rate_pct_per_hour"] - 3.0 / (40 / 60.0)) < 0.01


def test_a_window_without_a_restart_is_projected_as_before():
    w = dict(_window(used=22.0, now=LAST_OLD), restart=None)
    samples = [s for s in _week() if s["ts"] <= LAST_OLD.isoformat()]
    p = burn.project(w, samples, now=LAST_OLD)
    assert p["restart_at"] is None and p["earlier"] is None
    assert p["series"][0]["pct"] == 0.0 and p["series"][0]["t"] == p["window_start"]


# ---------------------------------------------------------------- the seven days

def test_days_before_a_restart_keep_their_usage_and_stop_counting():
    wk = _built()["daily"]["weeks"][0]
    days = wk["days"]
    assert wk["restart_at"] == RESTART.isoformat() and wk["restart_from_pct"] == 22.0
    assert [bool(d.get("before_restart")) for d in days] == [True] * 3 + [False] * 4
    # 22 points on the old meter: three whole days of it, and the morning of the fourth.
    before = sum(d["consumed_pct"] for d in days[:3]) + days[3]["earlier_pct"]
    assert abs(before - 22.0) < 0.05
    assert all("bank_after_pct" not in d for d in days[:3])
    # The restart's own day shows only what the new meter has counted.
    assert days[3]["status"] == "today" and days[3]["consumed_pct"] == 4.0
    assert wk["since_restart_pct"] == 4.0 and wk["total_pct"] == 26.0


def test_the_whole_allowance_is_shared_over_the_time_left():
    wk = _built()["daily"]["weeks"][0]
    days = wk["days"]
    left = (RESET - RESTART).total_seconds()
    full = 100.0 * 86400 / left
    assert abs(wk["day_share_pct"] - full) < 0.01
    # Seven hours of the restart's day were left, so it gets seven hours' share.
    part = 100.0 * (dt.datetime(2026, 12, 6, tzinfo=UTC) - RESTART).total_seconds() / left
    assert abs(days[3]["allotment_pct"] - part) < 0.01
    assert all(abs(d["allotment_pct"] - full) < 0.01 for d in days[4:])
    assert abs(sum(d["allotment_pct"] for d in days[3:]) - 100.0) < 0.02


def test_the_bank_starts_again_at_the_restart():
    """Three quiet days had banked 21 points of share. The meter that share
    belonged to is gone, so today may spend today's share and no more."""
    wk = _built()["daily"]["weeks"][0]
    today = wk["today"]
    assert wk["bank_before_today_pct"] == 0.0
    assert today["available_pct"] == today["allotment_pct"]
    assert abs(today["remaining_pct"] - (today["allotment_pct"] - 4.0)) < 0.01


def test_days_after_the_restart_bank_as_days_always_did():
    later = dt.datetime(2026, 12, 6, 6, 0, tzinfo=UTC)      # the day after
    w, samples = _window(4.0, later), _week()
    wk = daily.build(w, samples, now=later)["weeks"][0]
    d3, d4 = wk["days"][3], wk["days"][4]
    assert d3["status"] == "past" and d4["status"] == "today"
    assert abs(d3["bank_after_pct"] - (d3["allotment_pct"] - 4.0)) < 0.01
    assert abs(d4["available_pct"] - (d4["allotment_pct"] + d3["bank_after_pct"])) < 0.01


def test_a_week_without_a_restart_is_seven_equal_shares():
    w = _window(used=22.0, now=LAST_OLD)
    samples = [s for s in _week() if s["ts"] <= LAST_OLD.isoformat()]
    wk = daily.build(w, samples, now=LAST_OLD)["weeks"][0]
    assert wk["restart_at"] is None and wk["since_restart_pct"] is None
    assert wk["day_share_pct"] == 14.29
    assert all(d["allotment_pct"] == 14.29 and "before_restart" not in d for d in wk["days"])
    assert wk["converted"] is False and wk["total_now_pct"] == wk["total_pct"]


def test_a_week_from_the_old_plan_is_totalled_in_todays_points():
    """The bars stay what the meter read. Only the total is converted."""
    sc = plan.scale([{"at": RESTART, "factor": 2.0}])
    wk = daily.build(_window(), _week(), now=NOW, scale=sc)["weeks"][0]
    assert wk["total_pct"] == 26.0
    assert wk["total_now_pct"] == 48.0 and wk["converted"] is True     # 22 x 2, plus 4
    assert abs(sum(d["consumed_pct"] for d in wk["days"][:3]) + wk["days"][3]["earlier_pct"] - 22.0) < 0.05


# -------------------------------------------------------------------- the panel

def _hours():
    """A rhythm with the same ten working hours every day."""
    return panel.duty_weights({"cost": [1.0 if 8 <= h < 18 else 0.0 for h in range(24)],
                               "days": 90})


def test_pace_is_measured_from_the_restart_on_the_clock():
    w = panel.build_window(_built(), None)
    t_r, t1, now = RESTART.timestamp(), RESET.timestamp(), NOW.timestamp()
    assert w["restart_at"] == round(t_r, 3)
    assert abs(w["elapsed_pct"] - (now - t_r) / (t1 - t_r) * 100.0) < 0.06
    # The pace line starts where the meter did, and still ends at the whole allowance.
    assert w["reference"][0] == [round(t_r, 3), 0.0]
    assert w["reference"][-1] == [round(t1, 3), 100.0]
    # Used is the new meter; the old one is carried apart from it.
    assert w["observed"][0] == [round(t_r, 3), 0.0] and w["observed"][-1][1] == 4.0
    assert w["earlier"][-1] == [round(LAST_OLD.timestamp(), 3), 22.0]
    assert w["kicker"] == ("day 4 of 7 · meter back at 0%% since %s · 1%% of the time "
                           "from then to reset elapsed" % panel._fmt_when(t_r, now))


def test_a_window_without_a_restart_says_nothing_about_one():
    w = dict(_window(used=22.0, now=LAST_OLD), restart=None)
    samples = [s for s in _week() if s["ts"] <= LAST_OLD.isoformat()]
    w["projection"] = burn.project(w, samples, now=LAST_OLD)
    out = panel.build_window(w, None)
    assert out["restart_at"] is None and out["earlier"] is None
    assert "meter back" not in out["kicker"]
    assert out["reference"][0][1] == 0.0 and out["reference"][0][0] == out["t0"]


def test_the_forecast_after_a_restart_does_not_read_the_old_meter():
    """The failure this replaces: 4% "used across four days" projected to 8%.
    Forty minutes after a restart there is nothing of this meter's own to
    measure, so the slope is history's, applied to the working time left."""
    prior = {"expected_end": 150.0, "days_observed": 85.0, "converted": True,
             "last_rise": 50.0, "last_coverage": 1.0}
    b = panel.pace_basis(_built(), _hours(), prior)
    assert b["on"] and b["restart"] == RESTART.timestamp()
    assert b["basis"] == "history" and b["observed"] is None
    assert abs(b["end"] - (4.0 + 150.0 * (1 - b["d_now"]))) < 0.01
    out = panel.build_window(_built(), _hours(), prior)
    assert "converted to this plan's points" in out["detail"]
    assert out["source"] == "history"
    # Pace line: nothing before the restart, zero at it, the whole allowance at reset.
    assert out["reference"][0] == [round(RESTART.timestamp(), 3), 0.0]
    assert abs(out["reference"][-1][1] - 100.0) < 0.01
    assert all(a[1] <= c[1] + 1e-6 for a, c in zip(out["reference"], out["reference"][1:]))


def test_working_time_elapsed_is_counted_from_the_restart():
    out = panel.build_window(_built(), _hours())
    b = panel.pace_basis(_built(), _hours())
    want = (b["d_now"] - b["d_restart"]) / (1 - b["d_restart"]) * 100.0
    assert abs(out["elapsed_pct"] - want) < 0.06
    assert out["elapsed_pct"] < 10           # not the 50-odd percent of the week gone
    assert "of your working time from then to reset elapsed" in out["kicker"]


def test_a_quiet_stretch_after_a_restart_can_still_read_as_unused():
    """Idle is judged on what history expected since the restart, not since
    the window opened: 0% forty minutes in is an early start, not a habit."""
    prior = {"expected_end": 150.0, "days_observed": 85.0, "last_rise": 50.0,
             "last_coverage": 1.0}
    w = _built(used=0.0)
    w["projection"]["series"] = [x for x in w["projection"]["series"] if x["pct"] == 0.0]
    b = panel.pace_basis(w, _hours(), prior)
    assert b["basis"] == "history"


def test_the_bars_carry_each_days_own_share_and_the_note_says_why():
    change = {"at": RESTART, "factor": 2.0, "from": "ultra", "to": "max"}
    w = _built(changes=[change])
    v = panel.daily_view(w["daily"], w["restart"])
    days = v["days"]
    assert v["restart_at"] == round(RESTART.timestamp(), 3)
    assert [bool(d.get("before_restart")) for d in days] == [True] * 3 + [False] * 4
    assert all("share_pct" not in d for d in days[:3])
    assert abs(days[3]["share_pct"] - 8.91) < 0.01 and abs(days[4]["share_pct"] - 30.36) < 0.01
    assert abs(v["share_pct"] - 30.36) < 0.01
    assert v["today"] == "today: 4.0% of an 8.9% share, 4.9% left"
    when = panel._fmt_when(RESTART.timestamp())
    assert ("The meter went from 22%% back to 0%% %s %s, when the plan changed from Ultra "
            "to Max." % ("on" if " at " in when else "at", when)) in v["note"]
    assert "Greyed days came before that and no longer count." in v["note"]
    assert "30.4% for a whole day." in v["note"]
    assert "add up to the week" not in v["note"]      # with a restart they do not


def test_a_restart_with_under_a_day_left_does_not_quote_a_days_share():
    """2026-11-24: 94% back to 0% twelve hours before the reset."""
    late = RESET - dt.timedelta(hours=12)
    samples = [_s(START + dt.timedelta(hours=h), float(h // 2)) for h in range(1, 156)]
    samples += [_s(late, 0.0), _s(late + dt.timedelta(minutes=10), 2.0)]
    now = late + dt.timedelta(minutes=20)
    wk = daily.build(_window(2.0, now), samples, now=now)
    week = wk["weeks"][0]
    assert week["day_share_pct"] == 100.0 and week["days"][6]["allotment_pct"] == 100.0
    note = panel.daily_view(wk)["note"]
    assert "The whole 100% since then is for the time left before the reset." in note
    assert "for a whole day" not in note


def test_a_restart_nobody_recorded_a_reason_for_gives_none():
    w = _built()
    note = panel.daily_view(w["daily"], w["restart"])["note"]
    assert "The meter went from 22% back to 0%" in note and "plan changed" not in note


def test_an_ordinary_week_gives_every_bar_the_same_share():
    w = dict(_window(used=22.0, now=LAST_OLD), restart=None)
    samples = [s for s in _week() if s["ts"] <= LAST_OLD.isoformat()]
    v = panel.daily_view(daily.build(w, samples, now=LAST_OLD))
    assert v["restart_at"] is None
    assert all(d["share_pct"] == 14.29 and "before_restart" not in d for d in v["days"])
    assert "so the seven bars add up to the week" in v["note"]


def test_past_weeks_are_named_in_this_plans_points_once_any_is_converted():
    w = _built()
    d = w["daily"]
    d["weeks"].append({"current": False, "total_pct": 25.0, "total_now_pct": 50.0,
                       "converted": True, "days": []})
    d["weeks"].append({"current": False, "total_pct": 94.0, "total_now_pct": 188.0,
                       "converted": True, "days": []})
    assert panel.daily_view(d)["note"].endswith(
        "Past weeks in this plan's points, newest first: 50%, 188%.")
    for x in d["weeks"][1:]:
        x["converted"], x["total_now_pct"] = False, x["total_pct"]
    assert panel.daily_view(d)["note"].endswith("Past weeks, newest first: 25%, 94%.")


def test_a_or_an_follows_how_the_figure_is_said():
    assert panel._a("8.9%") == "an" and panel._a("11.0%") == "an" and panel._a("18.2%") == "an"
    assert panel._a("14.3%") == "a" and panel._a("1.8%") == "a" and panel._a("30.4%") == "a"
    assert panel._a("80.0%") == "an" and panel._a("100.0%") == "a"


def test_the_drop_down_gets_the_restart_and_the_old_line_only_with_series():
    w = _built()
    assert {"restart_at", "earlier"} <= set(panel.SERIES_FIELDS)
    limits = {"ok": True, "windows": [w]}
    full = panel.menubar({}, limits, series=True)["windows"][0]
    lean = panel.menubar({}, limits)["windows"][0]
    assert full["earlier"][-1][1] == 22.0 and full["daily"]["restart_at"] is not None
    assert "earlier" not in lean and "restart_at" not in lean


# ------------------------------------------------------------------ the command

def test_plan_change_is_timed_by_the_meters_own_restart(tmp_path, monkeypatch, capsys):
    path = str(tmp_path / "plan.json")
    monkeypatch.setattr(plan, "PATH", path)
    monkeypatch.setattr(store, "all_limit_samples", lambda since: ({"weekly_all": _week()}, {}))
    assert cli.main(["plan-change", "--from", "ultra", "--to", "max"]) == 0
    assert plan.load(path) == [{"at": RESTART, "factor": 2.0, "from": "ultra", "to": "max"}]
    assert "one point from before that is now counted as 2" in capsys.readouterr().out
    assert cli.main(["plan-change", "--list"]) == 0
    assert "ultra -> max" in capsys.readouterr().out


def test_plan_change_without_a_restart_asks_for_the_time(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(plan, "PATH", str(tmp_path / "plan.json"))
    monkeypatch.setattr(store, "all_limit_samples", lambda since: ({"weekly_all": []}, {}))
    assert cli.main(["plan-change", "--from", "ultra", "--to", "max"]) == 1
    assert "--at" in capsys.readouterr().out
    assert cli.main(["plan-change", "--from", "ultra", "--to", "max",
                     "--at", "2026-12-05T11:57:00-05:00"]) == 0
    assert plan.load()[0]["at"] == dt.datetime(2026, 12, 5, 16, 57, tzinfo=UTC)


def test_an_unknown_plan_is_refused_in_words(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(plan, "PATH", str(tmp_path / "plan.json"))
    assert cli.main(["plan-change", "--from", "ultra", "--to", "team",
                     "--at", RESTART.isoformat()]) == 1
    assert "not recorded" in capsys.readouterr().out
    assert plan.load() == []
