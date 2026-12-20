"""python3 -m bench: time bidbms against SQLite (and PostgreSQL), checking every answer.

Run from the repository's root. bench/README.md says what is measured and how.
"""

import argparse
import sys
from datetime import UTC, datetime
from pathlib import Path

from .engines import ENGINES, POSTGRES_DSN, Postgres, Unavailable
from .ops import OPS
from .report import REPO, as_json, busy, environment, markdown, save
from .runner import Plan, run

SIZES = "1000,10000,100000,1000000"


def _list(text: str) -> list[str]:
    return [part.strip() for part in text.split(",") if part.strip()]


def parse(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="python3 -m bench", description=__doc__)
    p.add_argument(
        "--engines",
        default="bidbms,sqlite",
        help=f"comma-separated, of {', '.join(ENGINES)} (default: %(default)s)",
    )
    p.add_argument(
        "--sizes",
        default=SIZES,
        help="table sizes in rows, comma-separated (default: %(default)s)",
    )
    p.add_argument(
        "--ops",
        default=",".join(op.name for op in OPS),
        help="operations to time, comma-separated (default: all)",
    )
    p.add_argument(
        "--durability",
        choices=("matched", "defaults"),
        default="matched",
        help="matched: no engine calls fsync, as bidbms never does; "
        "defaults: SQLite and PostgreSQL as they ship (default: %(default)s)",
    )
    p.add_argument("--min-runs", type=int, default=5)
    p.add_argument("--max-runs", type=int, default=1000)
    p.add_argument(
        "--budget",
        type=float,
        default=1.0,
        help="seconds of runs to aim for per operation and engine",
    )
    p.add_argument(
        "--quick",
        action="store_true",
        help="1,000 and 10,000 rows, 3 to 20 runs: checks everything works",
    )
    p.add_argument("--dir", type=Path, help="where the tables go (default: temp)")
    p.add_argument(
        "--json",
        type=Path,
        help="where to save every run (default: bench/results/<time>-<commit>.json)",
    )
    p.add_argument(
        "--postgres-dsn",
        default=POSTGRES_DSN,
        help="libpq connection string (default: the server bench/README.md starts)",
    )
    args = p.parse_args(argv)
    if args.quick:
        args.sizes, args.min_runs, args.max_runs, args.budget = "1000,10000", 3, 20, 0.2
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse(argv)
    unknown = [e for e in _list(args.engines) if e not in ENGINES]
    ops = [op for op in OPS if op.name in _list(args.ops)]
    if unknown or not ops:
        print(
            f"Unknown engine {unknown}; choose from {', '.join(ENGINES)}"
            if unknown
            else f"No known operation in --ops; choose from "
            f"{', '.join(op.name for op in OPS)}",
            file=sys.stderr,
        )
        return 2
    engines = [
        Postgres(args.postgres_dsn) if name == "postgres" else ENGINES[name]()
        for name in _list(args.engines)
    ]
    plan = Plan(
        engines=engines,
        sizes=[int(s) for s in _list(args.sizes)],
        ops=tuple(ops),
        durability=args.durability,
        min_runs=args.min_runs,
        max_runs=args.max_runs,
        budget_s=args.budget,
        folder=args.dir,
        progress=lambda message: print(message, file=sys.stderr, flush=True),
    )
    env = environment(plan)
    if warning := busy(env):
        print(f"Warning: {warning}", file=sys.stderr)
    try:
        outcome = run(plan)
    except Unavailable as exc:
        print(f"Can't measure: {exc}", file=sys.stderr)
        return 2
    data = as_json(env, outcome)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    path = (
        args.json or REPO / "bench" / "results" / f"{stamp}-{env['bidbms_commit']}.json"
    )
    save(data, path)
    print(markdown(data))
    print(f"Every run is in {path}", file=sys.stderr)
    if outcome.failed:
        print(
            f"{len(outcome.failed)} wrong answers; see 'Wrong answers'.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
