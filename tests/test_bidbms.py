"""Unit tests for BIDBMS using generic tables (independent of library-app)."""

from __future__ import annotations

import tempfile
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path

from bidbms import BIDBMS


class TestBIDBMS(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name) / "db"
        self.db = BIDBMS(self.data_dir)
        self.db.create_table("items", {"name": str, "qty": int})

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_init_and_query_building_do_not_touch_the_filesystem(self) -> None:
        fresh = Path(self._tmp.name) / "fresh"
        db = BIDBMS(fresh)
        self.assertFalse(fresh.exists())
        pending = (
            db.table("items")
            .where("name", "=", "bolt")
            .select("*")
        )
        self.assertEqual(
            repr(pending),
            "Query(_table='items', _filters=(('name', '=', 'bolt'),), _select=('*',))",
        )
        self.assertEqual(
            pending.sql(),
            ("SELECT * FROM items WHERE name = ?", ["bolt"]),
        )
        self.assertFalse(fresh.exists())
        with self.assertRaises(FileNotFoundError):
            pending.all()
        with self.assertRaises(ValueError):
            db.create_table("BadName", {"name": str})
        self.assertFalse(fresh.exists())
        BIDBMS(fresh).create_table("items", {"name": str})
        self.assertEqual(pending.all(), [])

    def test_insert_and_query_see_tables_made_by_another_instance(
        self,
    ) -> None:
        reader = BIDBMS(self.data_dir)
        self.assertEqual(reader.table("items").select("*").all(), [])
        writer = BIDBMS(self.data_dir)
        writer.create_table("tags", {"label": str})
        row = reader.table("tags").insert(label="urgent")
        self.assertEqual(reader.table("tags").select("*").all(), [row])

    def test_accepts_a_string_path(self) -> None:
        db = BIDBMS(str(self.data_dir))
        self.assertEqual(db.table("items").select("*").all(), [])
        fresh = str(Path(self._tmp.name) / "str_db")
        str_db = BIDBMS(fresh)
        str_db.create_table("notes", {"body": str})
        row = str_db.table("notes").insert(body="hello")
        self.assertEqual(str_db.table("notes").select("*").all(), [row])

    def test_create_table_writes_the_structure_and_header(self) -> None:
        self.assertEqual(
            (self.data_dir / "_structure.csv").read_text(),
            "table,column,type\nitems,name,str\nitems,qty,int\n",
        )
        self.assertEqual(
            (self.data_dir / "items.csv").read_text(), "name,qty\n"
        )
        self.assertEqual(BIDBMS(self.data_dir).table("items").select("*").all(), [])

    def test_create_table_allows_a_user_table_named_structure(
        self,
    ) -> None:
        self.db.create_table("structure", {"label": str})
        row = self.db.table("structure").insert(label="brick")
        self.assertEqual(self.db.table("structure").select("*").all(), [row])
        self.assertEqual(
            self.db.table("_structure")
            .where("table", "=", "structure")
            .select("*").all(),
            [{"table": "structure", "column": "label", "type": "str"}],
        )

    def test_create_table_sees_tables_made_by_another_instance(
        self,
    ) -> None:
        other = BIDBMS(self.data_dir)
        other.create_table("tags", {"label": str})
        with self.assertRaises(ValueError):
            self.db.create_table("tags", {"name": str})
        self.assertEqual(
            BIDBMS(self.data_dir).table("tags").select("*").all(), []
        )

    def test_create_table_rejects_bad_tables(self) -> None:
        bad = [
            ("items", {"name": str}),
            ("flags", {"active": bool}),
            ("scores", {"score": float}),
            ("_items", {"name": str}),
            ("_structure", {"name": str}),
            ("../outside", {"name": str}),
            ("Items2", {"name": str}),
            ("empty", {}),
            ("notes", {"bad-name": str}),
            ("from", {"name": str}),
            ("class", {"name": str}),
            ("notes", {"from": str}),
            ("notes", {"return": str}),
        ]
        for table, columns in bad:
            with self.subTest(table=table, columns=columns):
                with self.assertRaises(ValueError):
                    self.db.create_table(table, columns)
        self.assertFalse((self.data_dir.parent / "outside.csv").exists())
        self.assertEqual(
            (self.data_dir / "_structure.csv").read_text().count("\n"), 3
        )

    def test_table_can_read_structure_but_refuses_writes(self) -> None:
        rows = (
            self.db.table("_structure")
            .where("table", "=", "items")
            .select("*").all()
        )
        self.assertEqual(
            rows,
            [
                {"table": "items", "column": "name", "type": "str"},
                {"table": "items", "column": "qty", "type": "int"},
            ],
        )
        with self.assertRaises(ValueError):
            self.db.table("_structure").insert(
                table="tags", column="label", type="str"
            )
        with self.assertRaises(ValueError):
            self.db.table("_structure").insert_many(
                [{"table": "tags", "column": "label", "type": "str"}]
            )
        with self.assertRaises(ValueError):
            self.db.table("_structure").where("table", "=", "items").update(
                type="int"
            )
        with self.assertRaises(ValueError):
            self.db.table("_structure").update_all(type="int")
        with self.assertRaises(ValueError):
            self.db.table("_structure").where("table", "=", "items").delete()
        with self.assertRaises(ValueError):
            self.db.table("_structure").delete_all()
        self.assertEqual(
            (self.data_dir / "_structure.csv").read_text().count("\n"), 3
        )

    def test_create_table_refuses_an_existing_file(self) -> None:
        (self.data_dir / "tags.csv").write_text("label\nkept\n")
        with self.assertRaises(FileExistsError):
            self.db.create_table("tags", {"label": str})
        self.assertEqual(
            (self.data_dir / "tags.csv").read_text(), "label\nkept\n"
        )
        with self.assertRaises(ValueError):
            self.db.table("tags").select("*").all()

    def test_insert_appends_and_where_filters(self) -> None:
        items = self.db.table("items")
        bolt = items.insert(name="bolt", qty=10)
        nut = items.insert(name="nut", qty=25)
        self.assertEqual(bolt, {"name": "bolt", "qty": 10})
        self.assertEqual(
            (self.data_dir / "items.csv").read_text(),
            "name,qty\nbolt,10\nnut,25\n",
        )
        self.assertEqual(items.select("*").all(), [bolt, nut])
        self.assertEqual(items.where("qty", "=", 25).select("*").all(), [nut])
        self.assertEqual(
            items.where("name", "=", "bolt").where("qty", "=", 25).select("*").all(),
            [],
        )

    def test_empty_string_round_trips_as_trailing_comma(self) -> None:
        self.db.create_table("notes", {"title": str, "tag": str})
        notes = self.db.table("notes")
        row = notes.insert(title="first", tag="")
        self.assertEqual(
            (self.data_dir / "notes.csv").read_text(),
            "title,tag\nfirst,\n",
        )
        self.assertEqual(notes.where("tag", "=", "").select("*").all(), [row])

    def test_insert_rejects_bad_rows_without_writing(self) -> None:
        bad = [
            ({"name": "nut"}, ValueError),
            ({"name": "nut", "qty": 5, "bogus": 1}, ValueError),
            ({"name": "nut", "qty": "five"}, TypeError),
            ({"name": "nut", "qty": True}, TypeError),
        ]
        for values, error in bad:
            with self.subTest(values=values):
                with self.assertRaises(error):
                    self.db.table("items").insert(**values)
        with self.assertRaises(ValueError):
            self.db.table("items").where("name", "=", "bolt").insert(
                name="bolt", qty=1
            )
        self.assertEqual(
            (self.data_dir / "items.csv").read_text(), "name,qty\n"
        )

    def test_query_refuses_a_header_that_differs_from_structure(
        self,
    ) -> None:
        (self.data_dir / "items.csv").write_text(
            "qty,name\n10,bolt\n", encoding="utf-8"
        )
        with self.assertRaises(ValueError):
            self.db.table("items").where("name", "=", "bolt").select("*").all()

    def test_table_and_where_validate_lazily_and_stay_immutable(
        self,
    ) -> None:
        items = self.db.table("items")
        items.insert(name="bolt", qty=10)
        items.insert(name="bolt", qty=20)
        items.insert(name="nut", qty=10)

        # Building invalid queries succeeds without reading disk; terminals validate.
        missing = self.db.table("missing").select("*")
        bad_col = items.where("bogus", "=", "x")
        bad_gt = items.where("qty", ">", 5)
        bad_in = items.where("qty", "in", [5])  # type: ignore[arg-type]
        bad_is = items.where("qty", "is", None)  # type: ignore[arg-type]
        bad_str = items.where("qty", "=", "10")
        bad_bool = items.where("qty", "=", True)

        with self.assertRaises(ValueError):
            missing.all()
        with self.assertRaises(ValueError):
            self.db.table("missing").insert_many([])
        with self.assertRaises(ValueError):
            bad_col.select("*").all()
        with self.assertRaises(ValueError):
            bad_col.delete()
        with self.assertRaises(ValueError):
            bad_col.update(qty=1)
        with self.assertRaises(ValueError):
            bad_gt.select("*").all()
        with self.assertRaisesRegex(ValueError, "Unsupported operator"):
            bad_in.select("*").all()
        with self.assertRaisesRegex(ValueError, "Unsupported operator"):
            bad_is.select("*").all()
        with self.assertRaises(TypeError):
            bad_str.select("*").all()
        with self.assertRaises(TypeError):
            bad_bool.select("*").all()

        bolts = items.where("name", "=", "bolt")
        ten_bolts = bolts.where("qty", "=", 10)
        self.assertEqual(len(items.select("*").all()), 3)
        self.assertEqual(len(bolts.select("*").all()), 2)
        self.assertEqual(ten_bolts.select("*").all(), [{"name": "bolt", "qty": 10}])
        with self.assertRaises(FrozenInstanceError):
            bolts._filters = ()  # type: ignore[misc]
        self.assertEqual(
            repr(bolts),
            "Query(_table='items', _filters=(('name', '=', 'bolt'),), _select=None)",
        )

    def test_update_rewrites_matching_rows_and_preserves_order_and_mode(
        self,
    ) -> None:
        items = self.db.table("items")
        items.insert(name="bolt", qty=10)
        items.insert(name="nut", qty=25)
        items.insert(name="bolt", qty=5)
        mode_before = (self.data_dir / "items.csv").stat().st_mode

        updated = (
            items.where("name", "=", "bolt").update(name="hex bolt", qty=99)
        )
        self.assertEqual(updated, 2)
        self.assertEqual(
            (self.data_dir / "items.csv").stat().st_mode, mode_before
        )
        self.assertEqual(
            (self.data_dir / "items.csv").read_text(),
            "name,qty\nhex bolt,99\nnut,25\nhex bolt,99\n",
        )
        # Updating a matching row to its same value still counts as matched.
        self.assertEqual(items.where("name", "=", "nut").update(qty=25), 1)
        # No matching rows returns 0 and leaves the file intact.
        self.assertEqual(items.where("name", "=", "washer").update(qty=1), 0)
        # No leftover temporary files in data_dir.
        self.assertEqual(
            sorted(p.name for p in self.data_dir.iterdir()),
            ["_structure.csv", "items.csv"],
        )

    def test_update_all_and_delete_all_enforce_filter_rules(self) -> None:
        items = self.db.table("items")
        items.insert(name="bolt", qty=10)
        items.insert(name="nut", qty=25)

        with self.assertRaises(ValueError):
            items.update(qty=0)
        with self.assertRaises(ValueError):
            items.where("name", "=", "bolt").update()
        with self.assertRaises(ValueError):
            items.update_all()
        with self.assertRaises(ValueError):
            items.where("name", "=", "bolt").update_all(qty=0)
        with self.assertRaises(ValueError):
            items.delete()
        with self.assertRaises(ValueError):
            items.where("name", "=", "bolt").delete_all()

        self.assertEqual(items.update_all(qty=0), 2)
        self.assertEqual(
            items.select("*").all(),
            [{"name": "bolt", "qty": 0}, {"name": "nut", "qty": 0}],
        )
        self.assertEqual(items.delete_all(), 2)
        self.assertEqual(
            (self.data_dir / "items.csv").read_text(), "name,qty\n"
        )
        self.assertEqual(items.delete_all(), 0)

    def test_delete_removes_only_matching_rows(self) -> None:
        items = self.db.table("items")
        items.insert(name="bolt", qty=10)
        items.insert(name="nut", qty=25)
        items.insert(name="washer", qty=10)

        removed = items.where("qty", "=", 10).delete()
        self.assertEqual(removed, 2)
        self.assertEqual(
            (self.data_dir / "items.csv").read_text(),
            "name,qty\nnut,25\n",
        )

    def test_update_validates_columns_types_and_cleans_up_on_bad_header(
        self,
    ) -> None:
        items = self.db.table("items")
        items.insert(name="bolt", qty=10)
        with self.assertRaises(ValueError):
            items.where("name", "=", "bolt").update(bogus=1)
        with self.assertRaises(TypeError):
            items.where("name", "=", "bolt").update(qty="ten")
        with self.assertRaises(TypeError):
            items.where("name", "=", "bolt").update(qty=False)

        (self.data_dir / "items.csv").write_text(
            "qty,name\n10,bolt\n", encoding="utf-8"
        )
        with self.assertRaises(ValueError):
            items.where("name", "=", "bolt").update(qty=20)
        # Failed rewrite must not leave temporary files behind.
        self.assertEqual(
            sorted(p.name for p in self.data_dir.iterdir()),
            ["_structure.csv", "items.csv"],
        )

    def test_insert_and_update_allow_column_named_self(self) -> None:
        self.db.create_table("notes", {"self": str, "body": str})
        notes = self.db.table("notes")
        notes.insert(self="a", body="hello")
        count = notes.where("body", "=", "hello").update(self="b")
        self.assertEqual(count, 1)
        self.assertEqual(notes.select("*").all(), [{"self": "b", "body": "hello"}])

    def test_insert_many_validates_batch_before_writing(self) -> None:
        items = self.db.table("items")
        self.assertEqual(items.insert_many([]), 0)
        with self.assertRaises(ValueError):
            items.where("name", "=", "bolt").insert_many(
                [{"name": "bolt", "qty": 1}]
            )
        with self.assertRaises(TypeError):
            items.insert_many({})  # type: ignore
        with self.assertRaises(TypeError):
            items.insert_many("")  # type: ignore
        with self.assertRaises(TypeError):
            items.insert_many([{"name": "bolt", "qty": 1}, "bad"])  # type: ignore
        with self.assertRaises(ValueError):
            items.insert_many([{"name": "bolt", "qty": 1}, {"name": "nut"}])
        # Nothing was written when a later row in the batch failed.
        self.assertEqual(items.select("*").all(), [])

        count = items.insert_many(
            [
                {"name": "bolt", "qty": 10},
                {"name": "nut", "qty": 25},
            ]
        )
        self.assertEqual(count, 2)
        self.assertEqual(
            (self.data_dir / "items.csv").read_text(),
            "name,qty\nbolt,10\nnut,25\n",
        )

    def test_chained_where_and_special_characters_round_trip(
        self,
    ) -> None:
        self.db.create_table("notes", {"author": str, "body": str})
        notes = self.db.table("notes")
        notes.insert(
            author="Knausgård",
            body='Line 1, with "quotes"\nLine 2',
        )
        notes.insert(author="García Márquez", body="Keep me")
        notes.insert(author="Knausgård", body="Drop me")

        updated = (
            notes.where("author", "=", "Knausgård")
            .where("body", "=", 'Line 1, with "quotes"\nLine 2')
            .update(body='Edited, "still quoted"\nLine 2')
        )
        self.assertEqual(updated, 1)

        removed = (
            notes.where("author", "=", "Knausgård")
            .where("body", "=", "Drop me")
            .delete()
        )
        self.assertEqual(removed, 1)

        self.assertEqual(
            notes.select("*").all(),
            [
                {
                    "author": "Knausgård",
                    "body": 'Edited, "still quoted"\nLine 2',
                },
                {"author": "García Márquez", "body": "Keep me"},
            ],
        )

    def test_mutations_on_empty_table_return_zero(self) -> None:
        items = self.db.table("items")
        self.assertEqual(items.select("*").all(), [])
        self.assertEqual(
            items.where("name", "=", "bolt").update(qty=1), 0
        )
        self.assertEqual(items.update_all(qty=1), 0)
        self.assertEqual(items.where("name", "=", "bolt").delete(), 0)
        self.assertEqual(items.delete_all(), 0)

    def test_select_is_required_and_validates_lazily(self) -> None:
        items = self.db.table("items")
        items.insert(name="bolt", qty=10)
        items.insert(name="nut", qty=25)

        with self.assertRaisesRegex(ValueError, r"select\('\*'\)"):
            items.all()
        with self.assertRaisesRegex(ValueError, r"select\('\*'\)"):
            items.where("qty", "=", 25).all()

        # Invalid .select() calls only fail at execution, and can be overridden first.
        bad_empty = items.select()
        bad_type = items.select(123)  # type: ignore[arg-type]
        bad_star_mix = items.select("*", "name")
        bad_star_dup = items.select("*", "*")
        bad_unknown = items.select("bogus")
        bad_dup = items.select("name", "name")

        with self.assertRaises(ValueError):
            bad_empty.all()
        with self.assertRaises(TypeError):
            bad_type.all()
        with self.assertRaises(ValueError):
            bad_star_mix.all()
        with self.assertRaises(ValueError):
            bad_star_dup.all()
        with self.assertRaises(ValueError):
            bad_unknown.all()
        with self.assertRaises(ValueError):
            bad_dup.all()
        self.assertEqual(
            bad_unknown.select("name").where("qty", "=", 25).all(),
            [{"name": "nut"}],
        )

        # Projection, column order, and chaining order independence
        names_only = items.where("qty", "=", 25).select("name")
        self.assertEqual(names_only.all(), [{"name": "nut"}])
        self.assertEqual(
            items.select("name").where("qty", "=", 25).all(),
            [{"name": "nut"}],
        )
        reordered = items.select("qty", "name").where("name", "=", "bolt").all()
        self.assertEqual(reordered, [{"qty": 10, "name": "bolt"}])
        self.assertEqual(list(reordered[0]), ["qty", "name"])

        # Immutable branching: base query stays unselected and override copies
        with self.assertRaises(ValueError):
            items.all()
        all_cols = names_only.select("*")
        self.assertEqual(names_only.all(), [{"name": "nut"}])
        self.assertEqual(all_cols.all(), [{"name": "nut", "qty": 25}])
        self.assertEqual(
            repr(names_only),
            "Query(_table='items', _filters=(('qty', '=', 25),), _select=('name',))",
        )
        self.assertEqual(
            repr(all_cols),
            "Query(_table='items', _filters=(('qty', '=', 25),), _select=('*',))",
        )

    def test_sql_formats_query_attributes_without_touching_disk(self) -> None:
        fresh = Path(self._tmp.name) / "uncreated"
        db = BIDBMS(fresh)
        base = db.table("books")
        self.assertEqual(base.select("*").sql(), ("SELECT * FROM books", []))

        q = (
            base.where("author", "=", "Haruki Murakami")
            .select("title", "year", "lent_at")
        )
        self.assertEqual(
            q.sql(),
            (
                "SELECT title, year, lent_at FROM books WHERE author = ?",
                ["Haruki Murakami"],
            ),
        )
        chained = q.where("year", "=", 1994)
        self.assertEqual(
            chained.sql(),
            (
                "SELECT title, year, lent_at FROM books "
                "WHERE author = ? AND year = ?",
                ["Haruki Murakami", 1994],
            ),
        )
        self.assertFalse(fresh.exists())

    def test_sql_requires_select_like_all(self) -> None:
        items = self.db.table("items").where("name", "=", "bolt")
        # No hidden SELECT *: sql() refuses what all() refuses, by shape.
        with self.assertRaisesRegex(ValueError, r"sql\(\) requires \.select"):
            items.sql()
        with self.assertRaises(ValueError):
            items.select().sql()
        with self.assertRaises(TypeError):
            items.select(123).sql()  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            items.select("*", "name").sql()
        # all() keeps its own message.
        with self.assertRaisesRegex(ValueError, r"all\(\) requires \.select"):
            items.all()

    def test_write_methods_refuse_select(self) -> None:
        items = self.db.table("items")
        items.insert(name="bolt", qty=10)
        selected = items.select("name")
        filtered_selected = items.where("name", "=", "bolt").select("name")

        with self.assertRaises(ValueError):
            selected.insert(name="nut", qty=5)
        with self.assertRaises(ValueError):
            selected.insert_many([{"name": "nut", "qty": 5}])
        with self.assertRaises(ValueError):
            filtered_selected.update(qty=20)
        with self.assertRaises(ValueError):
            selected.update_all(qty=20)
        with self.assertRaises(ValueError):
            filtered_selected.delete()
        with self.assertRaises(ValueError):
            selected.delete_all()


if __name__ == "__main__":
    unittest.main()
