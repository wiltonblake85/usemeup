#!/usr/bin/env python3
"""
cli.py - the usemeup command.

    usemeup                 run the server the menu bar app reads (no web page)
    usemeup serve           the same, with flags
    usemeup verify          recount from raw transcripts and check the index
    usemeup ingest          re-scan transcripts without starting the server
    usemeup daily           a terminal table, no browser needed
    usemeup prices          show the resolved price table and where it came from
    usemeup agent install   keep it running 24/7 as a macOS LaunchAgent
    usemeup statusline      a Claude Code status line command that records rate limits
    usemeup plan-change     record a move between plans, so old weeks are converted
"""
import argparse
import sys

from . import config


def _fmt_usd(v):
    return "$%.2f" % v if v >= 1 else "$%.3f" % v


def _fmt_n(n):
    for unit, div in (("B", 1e9), ("M", 1e6), ("k", 1e3)):
        if n >= div:
            return "%.1f%s" % (n / div, unit)
    return str(int(n))


def cmd_serve(args):
    if args.port:
        config.PORT = args.port
    if args.demo:
        config.DEMO = True
    from . import server
    server.PORT = config.PORT
    # One startup path for the CLI, the LaunchAgent and the bundled server:
    # claim the port, and only then scan and sample. See server.run.
    return server.run(config.PORT)


def cmd_verify(args):
    from . import verify
    sys.argv = ["usemeup verify"]
    if args.days:
        sys.argv += ["--days", str(args.days)]
    if args.day:
        sys.argv += ["--day", args.day]
    return verify.main()


def cmd_ingest(args):
    from . import store
    def show(done, total, added):
        print("  %d/%d files, %d rows written" % (done, total, added), flush=True)
    info = store.ingest(show)
    print("%s calls indexed (%s files read, %s unchanged, %ss)" % (
        format(info["total_calls"], ","), format(info["files_scanned"], ","),
        format(info["files_unchanged"], ","), info["seconds"]))
    return 0


def cmd_daily(args):
    from . import parse_usage
    d = parse_usage.build()
    days = sorted(d["by_day"])[-args.days:]
    if not days:
        print("no usage found.")
        return 0
    print("%-12s %8s %10s %12s %12s" % ("day", "calls", "output", "cache read", "notional"))
    print("-" * 58)
    for day in days:
        v = d["by_day"][day]
        print("%-12s %8d %10s %12s %12s" % (
            day, v["calls"], _fmt_n(v["output"]), _fmt_n(v["cache_read"]), _fmt_usd(v["cost"])))
    t = d["totals"]
    print("-" * 58)
    print("%-12s %8d %10s %12s %12s" % (
        "all time", t["calls"], _fmt_n(t["output"]), _fmt_n(t["cache_read"]), _fmt_usd(t["cost"])))
    print("\ndays are cut in %s. Notional spend applies API list prices to your token"
          "\ncounts; a subscription is not billed this way." % d["timezone"])
    return 0


def cmd_prices(args):
    from . import pricing
    table, meta = pricing.load(force=args.refresh)
    print("source: %s" % meta.get("source"))
    if meta.get("age_hours") is not None:
        print("age   : %.1f hours" % meta["age_hours"])
    if meta.get("error"):
        print("note  : %s" % meta["error"])
    print("url   : %s" % meta.get("url", ""))
    print("models: %d\n" % meta.get("models", 0))
    hdr = "%-30s %9s %9s %9s %9s %9s"
    print(hdr % ("model", "input", "output", "write 5m", "write 1h", "read"))
    for k in sorted(table):
        v = table[k]
        print(hdr % (k[:30], "%.4g" % v["input"], "%.4g" % v["output"],
                     "%.4g" % v.get("cache_write_5m", 0), "%.4g" % v.get("cache_write_1h", 0),
                     "%.4g" % v.get("cache_read", 0)))
    print("\nall figures are USD per million tokens.")
    return 0


def cmd_agent(args):
    from . import agent
    if args.action == "install":
        return agent.install(auto_refresh=not args.no_auto_refresh, port=args.port)
    if args.action == "uninstall":
        return agent.uninstall()
    return agent.status()


def cmd_statusline(args):
    from . import statusline
    try:
        text = sys.stdin.read()
    except Exception:
        text = ""
    print(statusline.capture(text, args.passthrough))
    return 0


def cmd_plan_change(args):
    """Record a move from one plan to another, or list what is recorded.

    The time defaults to the last moment the all-models week went back to
    zero, because that is what a plan change does to the meter and the server
    has it to the five minutes.
    """
    from . import history, plan, store
    if args.list or not (args.old and args.new):
        changes = plan.load()
        if not changes:
            print("no plan change recorded (%s)." % plan.PATH)
        for c in changes:
            print("%s  %s -> %s  one point from before is worth %g now" % (
                c["at"].astimezone(config.LOCAL_TZ).strftime("%Y-%m-%d %H:%M"),
                c.get("from"), c.get("to"), c["factor"]))
        if not args.list:
            print("\nto record one: usemeup plan-change --from ultra --to max")
        return 0

    at = args.at
    if not at:
        samples, _names = store.all_limit_samples("2000-01-01T00:00:00+00:00")
        found = history.restarts(samples.get("weekly_all") or [])
        if not found:
            print("No moment was found where the weekly meter went back to zero, so the "
                  "time of the change is not known. Pass it with --at, for example "
                  "--at 2026-12-05T11:57:00-05:00.")
            return 1
        at = found[-1]["at"]
    try:
        c = plan.record(args.old, args.new, at, args.factor)
    except ValueError as e:
        print("not recorded: %s" % e)
        return 1
    print("recorded: %s -> %s at %s." % (
        c["from"], c["to"], c["at"].astimezone(config.LOCAL_TZ).strftime("%a %b %d, %I:%M %p")))
    print("one point from before that is now counted as %g. The server picks it up within "
          "fifteen minutes, or at once when it restarts." % c["factor"])
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="usemeup",
        description="Claude rate-limit pace for the macOS menu bar, measured against "
                    "your working hours.")
    sub = ap.add_subparsers(dest="cmd")

    s = sub.add_parser("serve", help="run the server the menu bar app reads")
    s.add_argument("--port", type=int, help="default 8787, or USEMEUP_PORT")
    s.add_argument("--demo", action="store_true",
                   help="redact project and session names, for screenshots")
    # There is no page to open any more. Still accepted, because every
    # LaunchAgent written before 2026-11-04, and the app's bundled server,
    # start the server with it.
    s.add_argument("--no-open", action="store_true", help=argparse.SUPPRESS)
    s.set_defaults(fn=cmd_serve)

    v = sub.add_parser("verify", help="recount from raw transcripts and check the index")
    v.add_argument("--days", type=int, default=0, help="only the most recent N days")
    v.add_argument("--day", help="a single YYYY-MM-DD")
    v.set_defaults(fn=cmd_verify)

    i = sub.add_parser("ingest", help="re-scan transcripts without serving")
    i.set_defaults(fn=cmd_ingest)

    dd = sub.add_parser("daily", help="a terminal table of daily usage")
    dd.add_argument("--days", type=int, default=14, help="how many days to show")
    dd.set_defaults(fn=cmd_daily)

    pr = sub.add_parser("prices", help="show the resolved price table and its source")
    pr.add_argument("--refresh", action="store_true", help="force a re-fetch")
    pr.set_defaults(fn=cmd_prices)

    ag = sub.add_parser("agent", help="run the server as a macOS LaunchAgent (24/7)")
    ag.add_argument("action", choices=["install", "uninstall", "status"])
    ag.add_argument("--port", type=int, help="serve on this port (default 8787)")
    ag.add_argument("--no-auto-refresh", action="store_true",
                    help="do not let the agent renew an expired Claude Code token")
    ag.set_defaults(fn=cmd_agent)

    sl = sub.add_parser("statusline",
                        help="Claude Code status line command: records rate limits, prints one line")
    sl.add_argument("--passthrough", help="an existing status line command to keep running")
    sl.set_defaults(fn=cmd_statusline)

    pc = sub.add_parser(
        "plan-change",
        help="record a move between plans, so weeks from the old one are converted")
    pc.add_argument("--from", dest="old", help="the plan you left: pro, max or ultra")
    pc.add_argument("--to", dest="new", help="the plan you are on now")
    pc.add_argument("--at", help="when, ISO 8601 (default: the meter's last restart)")
    pc.add_argument("--factor", type=float,
                    help="today's points per old point, if the plans are not in the table")
    pc.add_argument("--list", action="store_true", help="show what is recorded")
    pc.set_defaults(fn=cmd_plan_change)

    args = ap.parse_args(argv)
    if not args.cmd:
        # Bare `usemeup` serves, which is what almost everyone wants.
        args = ap.parse_args(["serve"])
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
