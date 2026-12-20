"""The benchmark itself: every answer is checked, and a wrong one voids its number."""

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from bench.__main__ import main
from bench.engines import Bidbms, Sqlite
from bench.ops import OPS
from bench.runner import LOADS, Plan, run

SIZE = 240


def _quick(*engines: Sqlite | Bidbms) -> Plan:
    return Plan(
        engines=list(engines), sizes=[SIZE], min_runs=2, max_runs=3, budget_s=0.001
    )


class WrongLookup(Sqlite):
    name = label = "wrong-lookup"

    def find(self, key: tuple) -> object:
        return []


class TakesDuplicates(Sqlite):
    name = label = "takes-duplicates"

    def open(self, folder: Path, durability: str) -> None:
        super().open(folder, durability)
        self.conn.execute("DROP TABLE books")
        self.conn.execute(
            "CREATE TABLE books (title TEXT, author TEXT, year INTEGER, "
            "copy INTEGER, lent_at TEXT)"
        )


class UpdatesNothing(Sqlite):
    name = label = "updates-nothing"

    def update(self, key: tuple, column: str, value: object) -> int:
        return 1


class TestBench(unittest.TestCase):
    def test_bidbms_and_sqlite_answer_every_operation_correctly(self) -> None:
        outcome = run(_quick(Bidbms(), Sqlite()))
        self.assertEqual(outcome.failed, [])
        for engine in ("bidbms", "sqlite"):
            timed = {
                r.op: len(r.runs_ns) for r in outcome.results if r.engine == engine
            }
            self.assertEqual(timed["load"], LOADS)
            for op in OPS:
                self.assertGreaterEqual(timed[op.name], 2, (engine, op.name))

    def test_a_fast_wrong_answer_voids_its_number(self) -> None:
        outcome = run(_quick(WrongLookup(), TakesDuplicates(), UpdatesNothing()))
        wrong = {(r.engine, r.op) for r in outcome.failed}
        self.assertEqual(
            wrong,
            {
                ("wrong-lookup", "find_by_key"),
                # an insert and an update are read back, so a lookup that
                # finds nothing fails them too, and the insert isn't undone
                ("wrong-lookup", "insert_one"),
                ("wrong-lookup", "update_one"),
                ("wrong-lookup", "check_after"),
                ("takes-duplicates", "insert_duplicate"),
                # the duplicate it took is then updated and deleted along with
                # the row, and the table no longer matches after the writes
                ("takes-duplicates", "update_one"),
                ("takes-duplicates", "delete_one"),
                ("takes-duplicates", "check_after"),
                ("updates-nothing", "update_one"),
            },
        )

    def test_the_command_line_saves_every_run_and_prints_tables(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "run.json"
            out, err = io.StringIO(), io.StringIO()
            args = [
                "--sizes",
                str(SIZE),
                "--min-runs",
                "1",
                "--max-runs",
                "2",
                "--budget",
                "0.001",
                "--json",
                str(path),
            ]
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = main(args)
            self.assertEqual(code, 0, err.getvalue())
            saved = json.loads(path.read_text())
        self.assertEqual(set(saved["engines"]), {"bidbms", "sqlite"})
        self.assertIn(f"## {SIZE:,} rows", out.getvalue())
        self.assertIn("| Find one row by its primary key |", out.getvalue())

    def test_postgres_that_isnt_answering_is_named_not_measured(self) -> None:
        err = io.StringIO()
        args = [
            "--engines",
            "postgres",
            "--sizes",
            "10",
            "--postgres-dsn",
            "host=127.0.0.1 port=9 connect_timeout=1",
        ]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = main(args)
        self.assertEqual(code, 2)
        self.assertIn("Can't measure", err.getvalue())


if __name__ == "__main__":
    unittest.main()
