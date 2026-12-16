"""Command line: scd2 generate | load | check | history | as-of | demo"""

from __future__ import annotations

import argparse
import random
import sys
import tempfile
from pathlib import Path

from scd2.checks import CHECKS, check_idempotent, reconcile_with_truth, run_checks
from scd2.generate import generate, read_truth, write_dataset
from scd2.loader import load_file
from scd2.queries import as_of, as_of_table, history
from scd2.schema import OPEN_END, connect, dim_rows


def _fmt_version(v: dict) -> str:
    end = "now" if v["valid_to"] == OPEN_END else v["valid_to"]
    flag = "current" if v["is_current"] else "       "
    if v["is_deleted"]:
        values = "(deleted)"
    else:
        values = f"{v['name']} | {v['email']} | {v['city']} | {v['tier']}"
    return f"  {v['valid_from']} -> {end:<19}  {flag}  {values}"


def _print_checks(results: dict) -> bool:
    ok = True
    for name, rows in results.items():
        mark = "PASS" if not rows else f"FAIL ({len(rows)})"
        print(f"  {mark:<10} {name}: {CHECKS[name][0]}")
        ok = ok and not rows
    return ok


def cmd_generate(args) -> int:
    ds = generate(days=args.days, customers=args.customers, seed=args.seed, start=args.start)
    paths = write_dataset(ds, args.out)
    rows = sum(len(r) for r in ds.files.values())
    print(f"Wrote {len(paths)} daily extracts ({rows} rows) and truth_events.csv to {args.out}")
    return 0


def cmd_load(args) -> int:
    conn = connect(args.db)
    for path in args.files:
        report = load_file(conn, path)
        print(report.summary())
        for bad in report.rejected_rows:
            print(f"    rejected line {bad['line']}: {bad['reason']}")
    return 0


def cmd_check(args) -> int:
    conn = connect(args.db)
    ok = _print_checks(run_checks(conn))
    if args.truth:
        mismatches = reconcile_with_truth(conn, read_truth(args.truth))
        print(f"  {'PASS' if not mismatches else 'FAIL':<10} matches_source_history: "
              f"{len(mismatches)} point-in-time mismatches")
        ok = ok and not mismatches
    return 0 if ok else 1


def cmd_history(args) -> int:
    conn = connect(args.db)
    rows = history(conn, args.customer)
    if not rows:
        print(f"No history for customer {args.customer}")
        return 1
    print(f"Customer {args.customer}:")
    for v in rows:
        print(_fmt_version(v))
    return 0


def cmd_as_of(args) -> int:
    conn = connect(args.db)
    if args.customer is not None:
        v = as_of(conn, args.customer, args.at)
        if v is None:
            print(f"Customer {args.customer} did not exist at {args.at}")
            return 1
        print(_fmt_version(v))
        return 0
    table = as_of_table(conn, args.at)
    print(f"{len(table)} customers existed at {args.at}")
    for key, vals in list(table.items())[: args.limit]:
        print(f"  {key:>5}  " + " | ".join(vals))
    return 0


def cmd_demo(args) -> int:
    work = Path(args.out or tempfile.mkdtemp(prefix="scd2-demo-"))
    ds = generate(days=args.days, customers=args.customers, seed=args.seed)
    paths = write_dataset(ds, work)
    print(f"1. Generated {len(paths)} messy daily extracts for a fictional customer table in {work}\n")

    conn = connect(str(work / "dim.db"))
    print("2. Loaded them in date order:")
    for p in paths:
        print("  " + load_file(conn, p).summary())

    ok, report = check_idempotent(conn, lambda: load_file(conn, paths[-1]))
    print(f"\n3. Re-ran {paths[-1].name}: {report.rows_written} rows written "
          f"({'idempotent' if ok else 'NOT idempotent'})")

    print("\n4. Checks on the history table:")
    checks_ok = _print_checks(run_checks(conn))

    truth = read_truth(work / "truth_events.csv")
    mismatches = reconcile_with_truth(conn, truth)
    print(f"\n5. Compared with the source's real history: {len(truth) * 2 - len(mismatches)}"
          f"/{len(truth) * 2} point-in-time lookups match")

    shuffled = paths[:]
    random.Random(args.seed).shuffle(shuffled)
    other = connect()
    for p in shuffled:
        load_file(other, p)
    same = dim_rows(other) == dim_rows(conn)
    print(f"6. Loaded the same files in a random order: history is "
          f"{'identical' if same else 'DIFFERENT'}")

    counts = {}
    for row in dim_rows(conn):
        counts[row[0]] = counts.get(row[0], 0) + 1
    busiest = max(counts, key=lambda k: (counts[k], -k))
    print(f"\n7. Full history of customer {busiest} (the one that changed most):")
    for v in history(conn, busiest):
        print(_fmt_version(v))
    middle = history(conn, busiest)[len(history(conn, busiest)) // 2]["valid_from"][:10]
    v = as_of(conn, busiest, middle)
    print(f"\n   As of the end of {middle} they looked like:")
    print(_fmt_version(v) if v else "   (did not exist)")

    all_ok = ok and checks_ok and not mismatches and same
    print("\nAll good." if all_ok else "\nSomething failed, see above.")
    return 0 if all_ok else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="scd2", description="Keep the full history of a changing table (SCD Type 2).")
    sub = p.add_subparsers(dest="cmd", required=True)

    g = sub.add_parser("generate", help="write fictional daily extracts")
    g.add_argument("--out", default="data")
    g.add_argument("--days", type=int, default=10)
    g.add_argument("--customers", type=int, default=40)
    g.add_argument("--seed", type=int, default=7)
    g.add_argument("--start", default="2026-12-01")
    g.set_defaults(func=cmd_generate)

    ld = sub.add_parser("load", help="load extract CSV files into the history table")
    ld.add_argument("files", nargs="+")
    ld.add_argument("--db", default="dim.db")
    ld.set_defaults(func=cmd_load)

    c = sub.add_parser("check", help="run the history checks")
    c.add_argument("--db", default="dim.db")
    c.add_argument("--truth", help="truth_events.csv from `scd2 generate`, to compare with")
    c.set_defaults(func=cmd_check)

    h = sub.add_parser("history", help="show every version of one customer")
    h.add_argument("customer", type=int)
    h.add_argument("--db", default="dim.db")
    h.set_defaults(func=cmd_history)

    a = sub.add_parser("as-of", help="what did the table (or one customer) look like at a moment")
    a.add_argument("at", help="YYYY-MM-DD (end of that day) or 'YYYY-MM-DD HH:MM:SS'")
    a.add_argument("--customer", type=int)
    a.add_argument("--limit", type=int, default=20)
    a.add_argument("--db", default="dim.db")
    a.set_defaults(func=cmd_as_of)

    d = sub.add_parser("demo", help="generate, load, re-run, check and query in one go")
    d.add_argument("--out")
    d.add_argument("--days", type=int, default=10)
    d.add_argument("--customers", type=int, default=40)
    d.add_argument("--seed", type=int, default=7)
    d.set_defaults(func=cmd_demo)
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
