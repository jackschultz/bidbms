"""Unit tests for BIDBMS using generic tables (independent of library-app)."""

from __future__ import annotations

import tempfile
import unittest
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

    def test_init_does_not_touch_the_filesystem(self) -> None:
        fresh = Path(self._tmp.name) / "fresh"
        db = BIDBMS(fresh)
        self.assertFalse(fresh.exists())
        with self.assertRaises(FileNotFoundError):
            db.find_by("items")
        with self.assertRaises(FileNotFoundError):
            db.insert("items", name="bolt", qty=1)
        with self.assertRaises(ValueError):
            db.create_table("BadName", {"name": str})
        self.assertFalse(fresh.exists())
        BIDBMS(fresh).create_table("items", {"name": str})
        self.assertEqual(db.find_by("items"), [])

    def test_insert_and_find_by_see_tables_made_by_another_instance(
        self,
    ) -> None:
        reader = BIDBMS(self.data_dir)
        self.assertEqual(reader.find_by("items"), [])
        writer = BIDBMS(self.data_dir)
        writer.create_table("tags", {"label": str})
        row = reader.insert("tags", label="urgent")
        self.assertEqual(reader.find_by("tags"), [row])

    def test_accepts_a_string_path(self) -> None:
        db = BIDBMS(str(self.data_dir))
        self.assertEqual(db.find_by("items"), [])
        fresh = str(Path(self._tmp.name) / "str_db")
        str_db = BIDBMS(fresh)
        str_db.create_table("notes", {"body": str})
        row = str_db.insert("notes", body="hello")
        self.assertEqual(str_db.find_by("notes"), [row])

    def test_create_table_writes_the_structure_and_header(self) -> None:
        self.assertEqual(
            (self.data_dir / "_structure.csv").read_text(),
            "table,column,type\nitems,name,str\nitems,qty,int\n",
        )
        self.assertEqual(
            (self.data_dir / "items.csv").read_text(), "name,qty\n"
        )
        self.assertEqual(BIDBMS(self.data_dir).find_by("items"), [])

    def test_create_table_allows_a_user_table_named_structure(
        self,
    ) -> None:
        self.db.create_table("structure", {"label": str})
        row = self.db.insert("structure", label="brick")
        self.assertEqual(self.db.find_by("structure"), [row])
        self.assertEqual(
            self.db.find_by("_structure", table="structure"),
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
            BIDBMS(self.data_dir).find_by("tags"), []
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
        ]
        for table, columns in bad:
            with self.subTest(table=table, columns=columns):
                with self.assertRaises(ValueError):
                    self.db.create_table(table, columns)
        self.assertFalse((self.data_dir.parent / "outside.csv").exists())
        self.assertEqual(
            (self.data_dir / "_structure.csv").read_text().count("\n"), 3
        )

    def test_find_by_reads_the_structure(self) -> None:
        self.assertEqual(
            self.db.find_by("_structure", table="items"),
            [
                {"table": "items", "column": "name", "type": "str"},
                {"table": "items", "column": "qty", "type": "int"},
            ],
        )

    def test_insert_refuses_the_structure(self) -> None:
        with self.assertRaises(ValueError):
            self.db.insert(
                "_structure", table="tags", column="label", type="str"
            )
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
            self.db.find_by("tags")

    def test_insert_appends_and_find_by_filters(self) -> None:
        bolt = self.db.insert("items", name="bolt", qty=10)
        nut = self.db.insert("items", name="nut", qty=25)
        self.assertEqual(bolt, {"name": "bolt", "qty": 10})
        self.assertEqual(
            (self.data_dir / "items.csv").read_text(),
            "name,qty\nbolt,10\nnut,25\n",
        )
        self.assertEqual(self.db.find_by("items"), [bolt, nut])
        self.assertEqual(self.db.find_by("items", qty=25), [nut])
        self.assertEqual(
            self.db.find_by("items", name="bolt", qty=25), []
        )

    def test_empty_string_round_trips_as_trailing_comma(self) -> None:
        self.db.create_table("notes", {"title": str, "tag": str})
        row = self.db.insert("notes", title="first", tag="")
        self.assertEqual(
            (self.data_dir / "notes.csv").read_text(),
            "title,tag\nfirst,\n",
        )
        self.assertEqual(self.db.find_by("notes", tag=""), [row])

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
                    self.db.insert("items", **values)
        self.assertEqual(
            (self.data_dir / "items.csv").read_text(), "name,qty\n"
        )

    def test_rejects_unknown_table_and_column(self) -> None:
        with self.assertRaises(ValueError):
            self.db.find_by("missing")
        with self.assertRaises(ValueError):
            self.db.insert("missing", name="x")
        with self.assertRaises(ValueError):
            self.db.find_by("items", bogus="x")
        with self.assertRaises(TypeError):
            self.db.find_by("items", qty="10")

    def test_find_by_refuses_a_header_that_differs_from_structure(
        self,
    ) -> None:
        (self.data_dir / "items.csv").write_text(
            "qty,name\n10,bolt\n", encoding="utf-8"
        )
        with self.assertRaises(ValueError):
            self.db.find_by("items", name="bolt")


if __name__ == "__main__":
    unittest.main()
