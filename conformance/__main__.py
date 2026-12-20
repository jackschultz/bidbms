"""python3 -m conformance: run the cases and print the report.

The reference is PostgreSQL. With a server running, every case runs on it
live. Without one, its answers saved in conformance/expected/ are used.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m conformance", description=__doc__)
    parser.add_argument(
        "--bidbms",
        metavar="FOLDER",
        help="run another checkout of bidbms: the folder that holds the bidbms package",
    )
    parser.add_argument(
        "--random", type=int, default=200, metavar="N", help="random cases to run (200)"
    )
    parser.add_argument(
        "--seed", type=int, help="run only the random case this seed makes"
    )
    parser.add_argument(
        "--record",
        action="store_true",
        help="save PostgreSQL's answers for the fixed cases",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="fail when no PostgreSQL server answers, and never use its saved answers",
    )
    parser.add_argument(
        "--postgres-dsn",
        metavar="DSN",
        help="where PostgreSQL is; BIDBMS_POSTGRES_DSN also sets it",
    )
    args = parser.parse_args(argv)
    if args.bidbms:
        sys.path.insert(0, str(Path(args.bidbms).resolve()))

    # after the path is set, so --bidbms chooses which bidbms is imported
    from .engines import Unavailable
    from .engines.bidbms_csv import Bidbms
    from .engines.sql import Postgres, Sqlite
    from .report import render
    from .run import (
        fixed_round,
        load_cases,
        printed_round,
        random_round,
        save_answers,
        saved_answers,
    )

    try:
        postgres: Postgres | None = Postgres(args.postgres_dsn)
    except Unavailable as exc:
        postgres = None
        if args.record or args.live:
            print(f"No live PostgreSQL: {exc}.", file=sys.stderr)
            return 2
    cases = load_cases()
    bidbms, sqlite = Bidbms(), Sqlite()
    versions = {"bidbms": bidbms.version(), "sqlite": sqlite.version()}
    if postgres is not None:
        versions["postgresql"] = postgres.version()
        reference = "PostgreSQL, live"
        if args.record:
            print(f"Saved PostgreSQL's answers in {save_answers(postgres, cases)}.\n")
    else:
        versions["postgresql"] = f"{saved_answers('postgresql')[0]} (saved answers)"
        reference = "PostgreSQL's saved answers; random cases against SQLite, live"

    verdicts = fixed_round(cases, [bidbms, sqlite], "postgresql", postgres)
    sqls = [sqlite] if postgres is None else [sqlite, postgres]
    verdicts += printed_round(cases, bidbms, sqls)
    seeds = [args.seed] if args.seed is not None else range(args.random)
    if postgres is not None:
        verdicts += random_round(seeds, [bidbms, sqlite], postgres)
    else:
        verdicts += random_round(seeds, [bidbms], sqlite)
    for engine in (bidbms, sqlite, postgres):
        if engine is not None:
            engine.close()
    print(render(verdicts, versions, reference))
    return 1 if any(v.result == "fail" for v in verdicts) else 0


if __name__ == "__main__":
    sys.exit(main())
