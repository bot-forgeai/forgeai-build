import argparse
import csv
import json
import sys
from datetime import datetime
from importlib.metadata import version as _get_version, PackageNotFoundError

from .data import breach_episodes, daily_rollup, filter_since, find_gaps, freshness, lifetime_totals, load_vitals, summarize
from .server import _load, make_server


def _get_package_version():
    try:
        return _get_version("eulerlib")
    except PackageNotFoundError:
        return "0.1.0"


def parse_thresholds(specs):
    """Turn ["temp_c=70", "load1=4"] into {"temp_c": 70.0, "load1": 4.0}.

    "metric<value" is accepted too (breach when the value falls below);
    the value lands in the same dict, and parse_below_metrics names it.
    """
    thresholds = {}
    for spec in specs or []:
        name, _, value = _split_spec(spec)
        thresholds[name] = float(value)
    return thresholds


def parse_below_metrics(specs):
    """Names of metrics whose threshold was given as "metric<value"."""
    return [_split_spec(spec)[0] for spec in specs or [] if _split_spec(spec)[1] == "<"]


def _split_spec(spec):
    for op in ("<", "="):
        if op in spec:
            name, _, value = spec.partition(op)
            return name, op, value
    raise ValueError(f"--threshold expects metric=value or metric<value, got {spec!r}")


def build_arg_parser():
    parser = argparse.ArgumentParser(
        prog="vitalsdash",
        description="Serve a local dashboard for a timestamp+metrics CSV.",
    )
    parser.add_argument("--version", action="version", version=_get_package_version())
    parser.add_argument("csv", help="path to a vitals CSV (header: timestamp,<metric>,...)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8099)
    parser.add_argument(
        "--threshold",
        action="append",
        type=threshold_spec,
        metavar="METRIC=VALUE",
        help="highlight a metric's chart when its latest value exceeds VALUE "
        "(repeatable, e.g. --threshold temp_c=70 --threshold load1=4); "
        "use METRIC<VALUE to flag a value falling below it "
        "(e.g. --threshold mem_available_mb<100)",
    )
    parser.add_argument(
        "--compare",
        metavar="CSV",
        help="a second vitals CSV to render side by side with the first, "
        "per shared metric (e.g. compare two boots or two machines)",
    )
    parser.add_argument(
        "--bar-by",
        metavar="COLUMN",
        help="explicitly group the bar chart by this column instead of "
        "auto-detecting it; needed when the CSV has more than one "
        "non-numeric column so auto-detect can't pick one unambiguously",
    )
    parser.add_argument(
        "--last-days",
        type=positive_days,
        metavar="N",
        help="only chart records within N days of the newest timestamp "
        "(per-boot bar chart still covers the whole file)",
    )
    parser.add_argument(
        "--since",
        type=since_date,
        metavar="DATE",
        help="with --summary, only use records at or after this ISO date or "
        "datetime (e.g. 2026-11-23, to skip everything before an outage)",
    )
    parser.add_argument(
        "--rate",
        action="append",
        default=[],
        metavar="METRIC",
        help="chart a cumulative counter (e.g. sectors_written) as a per-hour "
        "rate instead of a raw sawtooth; counter resets are dropped (repeatable)",
    )
    parser.add_argument(
        "--summary",
        action="store_true",
        help="print a per-metric text table (n, min, mean, max, p95, trend/day, latest) and "
        "exit instead of serving; exits 1 if any --threshold is breached, "
        "so it can gate a script",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="with --summary, print the rows as a JSON array instead of a text "
        "table (same exit code), for scripts that parse the output",
    )
    parser.add_argument(
        "--stale-after",
        type=positive_days,
        metavar="HOURS",
        help="with --summary, exit 1 (and warn on stderr) if the newest sample "
        "is more than HOURS old, so a stalled logger fails a script",
    )
    parser.add_argument(
        "--daily",
        metavar="METRIC",
        help="with --summary, print a per-day n/min/mean/max table for METRIC "
        "instead of the per-metric summary (honours --last-days and --rate)",
    )
    parser.add_argument(
        "--gaps",
        action="store_true",
        help="with --summary, list each logging gap (start, end, hours) instead of "
        "the per-metric summary (honours --last-days)",
    )
    parser.add_argument(
        "--lifetime",
        metavar="METRIC",
        help="with --summary, add up a per-boot cumulative counter (e.g. "
        "bytes_written_this_boot_gb) across all boots: each boot's peak, the "
        "total, and total per day over the logged span (groups by the CSV's "
        "one text column, or --bar-by)",
    )
    parser.add_argument(
        "--episodes",
        action="store_true",
        help="with --summary and --threshold, list each stretch of samples past "
        "a threshold (metric, start, end, samples, peak) instead of the "
        "per-metric summary (honours --last-days and --since)",
    )
    return parser


def format_episodes(rows):
    """Render [(metric, episode)] as an aligned table."""
    header = ("metric", "start", "end", "samples", "peak")
    body = [(m, e["start"], e["end"], str(e["n"]), f"{e['peak']:.4g}") for m, e in rows]
    widths = [max(len(row[i]) for row in [header] + body) for i in range(len(header))]
    return "\n".join("  ".join(c.ljust(w) if i < 3 else c.rjust(w) for i, (c, w) in enumerate(zip(row, widths)))
                     for row in [header] + body)


def format_lifetime(res):
    """Render lifetime_totals() as a per-group table plus a total line."""
    lines = [f"{res['group_column']:<10} first                last                 rows  {res['metric']}"]
    for g in res["groups"]:
        lines.append(f"{g['group'][:8]:<10} {g['first']:<20} {g['last']:<20} {g['rows']:>5}  {g['peak']:.4g}")
    lines.append(f"total over {len(res['groups'])} group(s): {res['total']:.4g}")
    if res["per_day"] is not None:
        lines.append(f"span {res['span_days']} days -> {res['per_day']:.4g} per day (lower bound)")
    return "\n".join(lines)


def format_daily(rows):
    """Render daily_rollup() rows as an aligned text table."""
    header = ("day", "n", "min", "mean", "max")
    body = [(r["day"], str(r["n"]), f"{r['min']:.4g}", f"{r['mean']:.4g}", f"{r['max']:.4g}") for r in rows]
    widths = [max(len(row[i]) for row in [header] + body) for i in range(len(header))]
    return "\n".join("  ".join(c.ljust(w) if i == 0 else c.rjust(w) for i, (c, w) in enumerate(zip(row, widths)))
                     for row in [header] + body)


def add_compare_means(rows, other_rows):
    """Set r["cmp_mean"] to the same metric's mean in other_rows (None if absent)."""
    other = {r["metric"]: r["mean"] for r in other_rows}
    for r in rows:
        r["cmp_mean"] = other.get(r["metric"])
    return rows


def format_summary(rows):
    """Render summarize() rows as an aligned text table; '!' marks a breach.

    Rows carrying "cmp_mean" (see add_compare_means) get two extra columns:
    the --compare file's mean and the difference (this minus that). Rows with a
    threshold also get breaches (samples past it, of n), the longest streak of
    them, and when the last one happened.
    """
    compare = any("cmp_mean" in r for r in rows)
    limits = any(r.get("breach_n") is not None for r in rows)
    header = ("metric", "n", "min", "mean", "max", "p95", "trend/d", "latest") + (("mean2", "diff") if compare else ()) \
        + (("breaches", "run", "last breach") if limits else ())
    body = []
    for r in rows:
        # uptime_hours resets on every reboot, so its mean/p95/trend describe the reboot
        # schedule, not the machine; show min/max/latest only.
        counter = r["metric"] == "uptime_hours"
        row = (r["metric"], str(r["n"]), f"{r['min']:.4g}", "-" if counter else f"{r['mean']:.4g}",
               f"{r['max']:.4g}", "-" if counter else f"{r['p95']:.4g}",
               "-" if counter or r["trend_per_day"] is None else f"{r['trend_per_day']:+.3g}",
               f"{r['latest']:.4g}" + (" !" if r["breached"] else ""))
        if compare:
            c = r.get("cmp_mean")
            row += ("-", "-") if c is None else (f"{c:.4g}", f"{r['mean'] - c:+.4g}")
        if limits:
            b = r.get("breach_n")
            row += ("-", "-", "-") if b is None else (
                f"{b}/{r['n']}", str(r["breach_longest_run"]), r["last_breach"] or "-")
        body.append(row)
    widths = [max(len(row[i]) for row in [header] + body) for i in range(len(header))]
    lines = ["  ".join(c.ljust(w) if i == 0 else c.rjust(w) for i, (c, w) in enumerate(zip(row, widths)))
             for row in [header] + body]
    return "\n".join(lines)


def positive_days(text):
    """argparse type for --last-days: a number of days greater than zero."""
    try:
        days = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid number of days: {text!r}")
    if not days > 0:
        raise argparse.ArgumentTypeError(f"must be greater than 0, got {text}")
    return days


def since_date(text):
    """argparse type for --since: an ISO date or datetime."""
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid ISO date: {text!r}")


def threshold_spec(text):
    """argparse type for --threshold: METRIC=VALUE or METRIC<VALUE, VALUE numeric."""
    try:
        name, _, value = _split_spec(text)
        float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected METRIC=VALUE or METRIC<VALUE with a numeric VALUE, got {text!r}")
    if not name:
        raise argparse.ArgumentTypeError(f"missing metric name in {text!r}")
    return text


def unknown_metrics(names, known):
    """Names not among the CSV's metric columns, in the order given."""
    return [n for n in names if n not in known]


def csv_columns(path):
    """Header names of a CSV (empty if there is no header)."""
    with open(path, newline="") as f:
        return next(csv.reader(f), [])


def main():
    parser = build_arg_parser()
    args = parser.parse_args()
    if args.json and not args.summary:
        parser.error("--json only applies together with --summary")
    if args.stale_after is not None and not args.summary:
        parser.error("--stale-after only applies together with --summary")

    if args.daily is not None and not args.summary:
        parser.error("--daily only applies together with --summary")
    if args.gaps and not args.summary:
        parser.error("--gaps only applies together with --summary")
    if args.lifetime is not None and not args.summary:
        parser.error("--lifetime only applies together with --summary")

    if args.episodes and not args.summary:
        parser.error("--episodes only applies together with --summary")
    if args.episodes and not args.threshold:
        parser.error("--episodes needs at least one --threshold")

    thresholds = parse_thresholds(args.threshold)
    try:
        known, _ = load_vitals(args.csv)
    except (OSError, ValueError) as e:
        sys.exit(f"vitalsdash: cannot read {args.csv}: {e}")
    if args.compare:
        try:
            load_vitals(args.compare)
        except (OSError, ValueError) as e:
            sys.exit(f"vitalsdash: cannot read --compare {args.compare}: {e}")
    if args.bar_by is not None and args.bar_by not in csv_columns(args.csv):
        print(f"vitalsdash: warning: --bar-by {args.bar_by!r} matches no column in {args.csv} "
              f"(bar chart will not be drawn)", file=sys.stderr)
    for flag, names in (("--threshold", thresholds), ("--rate", args.rate)):
        for name in unknown_metrics(names, known):
            print(f"vitalsdash: warning: {flag} {name!r} matches no column in {args.csv} "
                  f"(columns: {', '.join(known)})", file=sys.stderr)
    if args.summary and args.lifetime is not None:
        res = lifetime_totals(args.csv, args.lifetime, args.bar_by)
        if res is None:
            sys.exit(f"vitalsdash: --lifetime {args.lifetime!r} needs a numeric column and exactly one "
                     f"text column to group by (or --bar-by COLUMN); columns: {', '.join(known)}")
        print(json.dumps(res, indent=2) if args.json else format_lifetime(res))
        sys.exit(0)
    if args.summary:
        metric_names, records = _load(args.csv, args.rate, args.last_days)
        records = filter_since(records, args.since)
        if args.daily is not None:
            if args.daily not in metric_names:
                sys.exit(f"vitalsdash: --daily {args.daily!r} matches no metric (metrics: {', '.join(metric_names)})")
            rolled = daily_rollup(records, args.daily)
            print(json.dumps(rolled, indent=2) if args.json else format_daily(rolled))
            sys.exit(0)
        if args.episodes:
            below = parse_below_metrics(args.threshold)
            found = [(name, e) for name, limit in thresholds.items() if name in metric_names
                     for e in breach_episodes([(r["timestamp"], r[name]) for r in records if name in r],
                                              limit, name in below)]
            found.sort(key=lambda pair: pair[1]["start"])
            if args.json:
                print(json.dumps([{"metric": m, **e} for m, e in found], indent=2))
            elif found:
                print(format_episodes(found))
            else:
                print("no threshold breaches")
            sys.exit(0)
        if args.gaps:
            found = find_gaps(records)
            if args.json:
                print(json.dumps(found, indent=2))
            elif found:
                print("start                end                  hours  cause")
                for g in found:
                    cause = {True: "reboot", False: "logger"}.get(g.get("reboot"), "-")
                    print(f"{g['start']:<20} {g['end']:<20} {g['hours']:>6}  {cause}")
            else:
                print("no logging gaps")
            sys.exit(0)
        rows = summarize(metric_names, records, thresholds, parse_below_metrics(args.threshold))
        if args.compare:
            names2, records2 = _load(args.compare, args.rate, args.last_days)
            add_compare_means(rows, summarize(names2, records2))
        fresh = freshness(records)
        print(json.dumps(rows, indent=2) if args.json else format_summary(rows))
        stale = bool(fresh and args.stale_after is not None and fresh["age_hours"] > args.stale_after)
        if fresh and not args.json:
            print(f"newest sample {fresh['newest']} ({fresh['age_hours']:.1f}h ago); "
                  f"{fresh['gaps']} logging gap(s), longest {fresh['longest_gap_hours']}h")
        if stale:
            print(f"vitalsdash: stale: newest sample is {fresh['age_hours']:.1f}h old "
                  f"(limit {args.stale_after}h)", file=sys.stderr)
        sys.exit(1 if stale or any(r["breached"] for r in rows) else 0)
    server = make_server(
        args.csv,
        host=args.host,
        port=args.port,
        thresholds=thresholds,
        below=parse_below_metrics(args.threshold),
        compare_path=args.compare,
        group_by=args.bar_by,
        last_days=args.last_days,
        rate=args.rate,
    )
    print(f"vitalsdash serving {args.csv} at http://{args.host}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
