"""The conformance suite, run the way CI can: no PostgreSQL server needed.

The fixed cases are judged against PostgreSQL's saved answers, and random
cases against SQLite, live. BIDBMS_CONFORMANCE_CASES runs more random cases
than the 200 here, and BIDBMS_CONFORMANCE_SEED replays one.
"""

import contextlib
import io
import os
import sqlite3
import unittest
from datetime import date
from decimal import Decimal

from conformance import differences
from conformance.__main__ import main
from conformance.engines.bidbms_csv import Bidbms
from conformance.engines.sql import Sqlite
from conformance.generate import cut_down, random_case
from conformance.run import (
    HERE,
    check_printed,
    fixed_round,
    judge,
    load_cases,
    play,
    random_round,
    saved_answers,
)
from conformance.same import same
from conformance.shapes import (
    Case,
    Column,
    Insert,
    Join,
    Number,
    Read,
    Rows,
    Table,
    check_foreign_keys,
    outcome_from_json,
    outcome_to_json,
)

CASES = load_cases()
RANDOM_CASES = int(os.environ.get("BIDBMS_CONFORMANCE_CASES", "200"))


def rows(*values: tuple) -> Rows:
    width = len(values[0]) if values else 1
    return Rows(tuple(f"c{i}" for i in range(width)), ("int",) * width, values)


class TestSame(unittest.TestCase):
    def test_a_list_must_match_row_for_row(self) -> None:
        self.assertIsNone(same(rows((1,), (2,)), rows((1,), (2,)), "list"))
        self.assertIsNotNone(same(rows((2,), (1,)), rows((1,), (2,)), "list"))

    def test_a_bag_ignores_order_and_counts_repeats(self) -> None:
        self.assertIsNone(same(rows((2,), (1,)), rows((1,), (2,)), "bag"))
        self.assertIsNotNone(same(rows((1,), (1,)), rows((1,), (2,)), "bag"))
        self.assertIsNotNone(same(rows((1,)), rows((1,), (1,)), "bag"))

    def test_a_bag_still_checks_the_columns_it_was_sorted_by(self) -> None:
        # sorted by the first column: the tied rows may swap, the years may not
        mine = rows((1965, "a"), (1965, "b"), (1987, "c"))
        swapped = rows((1965, "b"), (1965, "a"), (1987, "c"))
        backwards = rows((1987, "c"), (1965, "a"), (1965, "b"))
        self.assertIsNone(same(swapped, mine, "bag", (0,)))
        self.assertIsNotNone(same(backwards, mine, "bag", (0,)))

    def test_a_value_is_the_same_only_with_the_same_type(self) -> None:
        self.assertIsNotNone(same(rows((True,)), rows((1,))))
        self.assertIsNotNone(same(rows((1.0,)), rows((1,))))
        self.assertIsNone(same(rows((Decimal("1.10"),)), rows((Decimal("1.1"),))))

    def test_a_refusal_is_not_an_answer(self) -> None:
        self.assertIsNotNone(same(Number(0), rows()))
        self.assertIsNone(same(Number(3), Number(3)))


class TestShapes(unittest.TestCase):
    def test_every_case_survives_being_written_and_read_back(self) -> None:
        for case in CASES:
            with self.subTest(case=case.name):
                self.assertEqual(Case.from_json(case.to_json(), case.area), case)

    def test_an_outcome_survives_being_written_and_read_back(self) -> None:
        answer = Rows(("day", "d"), ("date", "decimal"), ((date(2026, 3, 1), None),))
        self.assertEqual(outcome_from_json(outcome_to_json(answer)), answer)

    def test_a_foreign_key_points_at_a_primary_key_listed_before_it(self) -> None:
        authors = Table(
            "authors", (Column("id", "int"), Column("name", "text")), ("id",)
        )

        def books(parent: str, key: str, kind: str = "int") -> Table:
            columns = (Column("id", "int"), Column("author_id", kind))
            return Table("books", columns, ("id",), (), (("author_id", parent, key),))

        check_foreign_keys((authors, books("authors", "id")))
        wrong = {
            "not listed before it": (books("authors", "id"), authors),
            "primary key": (authors, books("authors", "name", "text")),
            "differ in type": (authors, books("authors", "id", "text")),
        }
        for why, tables in wrong.items():
            with self.assertRaisesRegex(ValueError, why):
                check_foreign_keys(tables)

    def test_a_left_join_needs_more_than_a_join(self) -> None:
        inner = Read(
            "books", joins=(Join("authors", ("books.author_id", "authors.id")),)
        )
        left = Read(
            "books", joins=(Join("authors", ("books.author_id", "authors.id"), "left"),)
        )
        self.assertEqual(left.needs() - inner.needs(), {"join.left", "null"})

    def test_a_paged_read_must_order_by_the_primary_key(self) -> None:
        table = Table("t", (Column("id", "int"), Column("n", "int")), ("id",))
        with self.assertRaisesRegex(ValueError, "order by the primary key"):
            Read("t", order_by=(("n", "asc", "last"),), limit=1).check({"t": table})
        Read(
            "t", order_by=(("n", "asc", "last"), ("id", "asc", "last")), limit=1
        ).check({"t": table})


class TestFixedCases(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bidbms, cls.sqlite = Bidbms(), Sqlite()
        found = fixed_round(CASES, [cls.bidbms, cls.sqlite], "postgresql", None)
        cls.verdicts = {(v.engine, v.case): v for v in found}

    @classmethod
    def tearDownClass(cls) -> None:
        cls.bidbms.close()
        cls.sqlite.close()

    def test_every_case_has_postgresqls_saved_answer(self) -> None:
        _, saved = saved_answers("postgresql")
        stale = [c.name for c in CASES if saved.get(c.name, ("",))[0] != c.digest()]
        self.assertEqual(stale, [], "run python3 -m conformance --record")

    def test_no_engine_fails_a_case(self) -> None:
        failed = [
            f"{v.engine} {v.case}: {v.detail}"
            for v in self.verdicts.values()
            if v.result in ("fail", "no reference")
        ]
        self.assertEqual(failed, [])

    def test_a_case_ahead_of_an_engine_is_not_built_and_not_a_failure(self) -> None:
        # sqlite has no decimal, and the suite's sqlite engine has no like
        verdict = self.verdicts["sqlite", "decimal_ignores_trailing_zeros"]
        self.assertEqual(
            (verdict.result, verdict.detail), ("not built", "type.decimal")
        )
        ahead = ("joins", "foreign_keys", "library")
        for case in (c for c in CASES if c.area in ahead):
            self.assertEqual(self.verdicts["sqlite", case.name].result, "same")
            built = case.needs() <= self.bidbms.features()
            want = "same" if built else "not built"
            self.assertEqual(self.verdicts["bidbms", case.name].result, want)

    def test_a_case_shows_exactly_the_differences_it_names(self) -> None:
        for case in CASES:
            verdict = self.verdicts["bidbms", case.name]
            if verdict.result == "not built":
                continue
            listed = (
                tuple(verdict.detail.split(", ")) if verdict.result == "listed" else ()
            )
            self.assertEqual(listed, case.shows, case.name)

    def test_every_difference_in_an_engines_answers_has_a_case(self) -> None:
        # a difference in printed SQL is shown by the check of that SQL, below
        shown = {d for case in CASES for d in case.shows}
        for d in differences.DIFFERENCES:
            if d.engine != "bidbms sql()":
                self.assertIn(d.id, shown)

    def test_the_sql_bidbms_prints_answers_as_bidbms_did(self) -> None:
        listed: set[str] = set()
        for case in CASES:
            verdict = check_printed(case, self.bidbms, self.sqlite)
            if verdict is None:
                continue
            self.assertNotEqual(verdict.result, "fail", verdict.detail)
            if verdict.result == "listed":
                listed.update(verdict.detail.split(", "))
        # SQLite is the SQL engine here: PostgreSQL's take a running server
        on_sqlite = {
            d.id
            for d in differences.DIFFERENCES
            if d.engine == "bidbms sql()" and d.reference == "sqlite"
        }
        self.assertEqual(listed, on_sqlite)

    def test_the_differences_page_is_what_the_list_says(self) -> None:
        page = (HERE / "DIFFERENCES.md").read_text(encoding="utf-8")
        self.assertEqual(page, differences.render())


class TestRandomCases(unittest.TestCase):
    def test_random_writes_and_reads_give_sqlites_answers(self) -> None:
        only = os.environ.get("BIDBMS_CONFORMANCE_SEED")
        seeds = [int(only)] if only else range(RANDOM_CASES)
        bidbms, sqlite = Bidbms(), Sqlite()
        try:
            found = random_round(seeds, [bidbms], sqlite)
        finally:
            bidbms.close()
            sqlite.close()
        failed = [
            f"{v.engine} {v.case}: {v.detail}" for v in found if v.result == "fail"
        ]
        replay = (
            "BIDBMS_CONFORMANCE_SEED=<seed> python3 -m unittest tests.test_conformance"
        )
        self.assertEqual(failed, [], f"replay one with {replay}")

    def test_the_same_seed_makes_the_same_case(self) -> None:
        sqlite = Sqlite()
        features = sqlite.features()
        sqlite.close()
        self.assertEqual(random_case(7, features), random_case(7, features))
        self.assertNotEqual(random_case(7, features), random_case(8, features))


class TakesDuplicates(Sqlite):
    """SQLite with no keys on its tables, so it takes a row bidbms refuses."""

    def start(self, tables) -> None:
        super().start([Table(t.name, t.columns, ()) for t in tables])

    def execute(self, sql, params=()):
        return super().execute(sql.replace(", PRIMARY KEY ()", ""), params)


class DropsARow(Sqlite):
    def do_read(self, step, tables):
        answer = super().do_read(step, tables)
        return Rows(answer.columns, answer.types, answer.rows[:-1])


class SortsBackwards(Sqlite):
    def do_read(self, step, tables):
        answer = super().do_read(step, tables)
        return Rows(answer.columns, answer.types, answer.rows[::-1])


class CountsOneMore(Sqlite):
    def do_count(self, step, tables):
        return Number(super().do_count(step, tables).count + 1)


class ForgetsTheFilter(Sqlite):
    def do_delete(self, step, tables):
        return super().do_delete(type(step)(step.table), tables)


class IgnoresForeignKeys(Sqlite):
    """SQLite as it comes: a foreign key is written down and never checked."""

    @staticmethod
    def _connect():
        return sqlite3.connect(":memory:", isolation_level=None)


class LeftJoinsAsInner(Sqlite):
    def execute(self, sql, params=()):
        return super().execute(sql.replace(" LEFT JOIN ", " JOIN "), params)


class TestTheSuiteCatchesAWrongEngine(unittest.TestCase):
    """An engine that answers wrong has to fail, or the suite proves nothing."""

    def test_each_wrong_engine_fails_a_fixed_case(self) -> None:
        wrong = (
            TakesDuplicates,
            DropsARow,
            SortsBackwards,
            CountsOneMore,
            ForgetsTheFilter,
        )
        for kind in wrong:
            engine = kind()
            try:
                found = fixed_round(CASES, [engine], "postgresql", None)
            finally:
                engine.close()
            failed = [v.case for v in found if v.result == "fail"]
            self.assertTrue(failed, f"{kind.__name__} failed no case")

    def test_a_wrong_engine_fails_in_the_area_it_is_wrong_about(self) -> None:
        by_area = {c.name: c.area for c in CASES}
        wrong = {
            IgnoresForeignKeys: {"foreign_keys"},
            LeftJoinsAsInner: {"joins", "library", "group_by"},
        }
        for kind, areas in wrong.items():
            engine = kind()
            try:
                found = fixed_round(CASES, [engine], "postgresql", None)
            finally:
                engine.close()
            failed = {by_area[v.case] for v in found if v.result == "fail"}
            self.assertEqual(failed, areas, kind.__name__)

    def test_a_failing_case_is_cut_down_to_the_steps_that_matter(self) -> None:
        table = Table("t", (Column("c0", "int"),), ("c0",))
        read = Read("t")
        again = Insert("t", {"c0": 1})
        case = Case("planted", (table,), {}, (read, again, read, again))
        right, wrong = Sqlite(), TakesDuplicates()

        def fails(one: Case) -> bool:
            verdict = judge(one, "wrong", play(one, wrong), "sqlite", play(one, right))
            return verdict.result == "fail"

        try:
            self.assertTrue(fails(case))
            self.assertEqual(cut_down(case, fails).steps, (again, again))
        finally:
            right.close()
            wrong.close()


class TestTheCommand(unittest.TestCase):
    def test_a_live_run_with_no_server_fails(self) -> None:
        # falling back to the saved answers would pass having checked nothing live
        said = io.StringIO()
        with contextlib.redirect_stderr(said):
            code = main(["--live", "--postgres-dsn", "host=/nowhere port=1"])
        self.assertEqual(code, 2)
        self.assertIn("No live PostgreSQL", said.getvalue())


if __name__ == "__main__":
    unittest.main()
