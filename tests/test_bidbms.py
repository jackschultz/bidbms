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
        self.assertEqual(BIDBMS(self.data_dir).find_by("tags"), [])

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

    def test_structure_can_be_read_but_refuses_writes(self) -> None:
        rows = self.db.find_by("_structure", table="items")
        self.assertEqual(
            rows,
            [
                {"table": "items", "column": "name", "type": "str"},
                {"table": "items", "column": "qty", "type": "int"},
            ],
        )
        with self.assertRaises(ValueError):
            self.db.insert(
                "_structure", table="tags", column="label", type="str"
            )
        with self.assertRaises(ValueError):
            self.db.insert_many(
                "_structure",
                [{"table": "tags", "column": "label", "type": "str"}],
            )
        with self.assertRaises(ValueError):
            self.db.update(
                "_structure",
                where={"table": "items"},
                values={"type": "int"},
            )
        with self.assertRaises(ValueError):
            self.db.update_all("_structure", type="int")
        with self.assertRaises(ValueError):
            self.db.delete("_structure", table="items")
        with self.assertRaises(ValueError):
            self.db.delete_all("_structure")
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
        with self.assertRaises(ValueError):
            self.db.insert("missing", name="nut", qty=1)
        self.assertEqual(
            (self.data_dir / "items.csv").read_text(), "name,qty\n"
        )

    def test_find_by_validates_table_columns_types_and_header(
        self,
    ) -> None:
        with self.assertRaises(ValueError):
            self.db.find_by("missing")
        with self.assertRaises(ValueError):
            self.db.find_by("items", bogus="x")
        with self.assertRaises(TypeError):
            self.db.find_by("items", qty="10")
        with self.assertRaises(TypeError):
            self.db.find_by("items", qty=True)

        (self.data_dir / "items.csv").write_text(
            "qty,name\n10,bolt\n", encoding="utf-8"
        )
        with self.assertRaises(ValueError):
            self.db.find_by("items", name="bolt")

    def test_update_rewrites_matching_rows_and_preserves_order_and_mode(
        self,
    ) -> None:
        self.db.insert("items", name="bolt", qty=10)
        self.db.insert("items", name="nut", qty=25)
        self.db.insert("items", name="bolt", qty=5)
        mode_before = (self.data_dir / "items.csv").stat().st_mode

        updated = self.db.update(
            "items",
            where={"name": "bolt"},
            values={"name": "hex bolt", "qty": 99},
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
        self.assertEqual(
            self.db.update(
                "items", where={"name": "nut"}, values={"qty": 25}
            ),
            1,
        )
        # No matching rows returns 0 and leaves the file intact.
        self.assertEqual(
            self.db.update(
                "items", where={"name": "washer"}, values={"qty": 1}
            ),
            0,
        )
        # No leftover temporary files in data_dir.
        self.assertEqual(
            sorted(p.name for p in self.data_dir.iterdir()),
            ["_structure.csv", "items.csv"],
        )

    def test_update_all_and_delete_all_enforce_filter_rules(self) -> None:
        self.db.insert("items", name="bolt", qty=10)
        self.db.insert("items", name="nut", qty=25)

        with self.assertRaises(ValueError):
            self.db.update("items", where={}, values={"qty": 0})
        with self.assertRaises(ValueError):
            self.db.update("items", where={"name": "bolt"}, values={})
        with self.assertRaises(TypeError):
            self.db.update("items", where=[("name", "bolt")], values={"qty": 0})  # type: ignore
        with self.assertRaises(TypeError):
            self.db.update("items", where={"name": "bolt"}, values=[("qty", 0)])  # type: ignore
        with self.assertRaises(ValueError):
            self.db.update_all("items")
        with self.assertRaises(ValueError):
            self.db.delete("items")

        self.assertEqual(self.db.update_all("items", qty=0), 2)
        self.assertEqual(
            self.db.find_by("items"),
            [{"name": "bolt", "qty": 0}, {"name": "nut", "qty": 0}],
        )
        self.assertEqual(self.db.delete_all("items"), 2)
        self.assertEqual(
            (self.data_dir / "items.csv").read_text(), "name,qty\n"
        )
        self.assertEqual(self.db.delete_all("items"), 0)

    def test_delete_removes_only_matching_rows(self) -> None:
        self.db.insert("items", name="bolt", qty=10)
        self.db.insert("items", name="nut", qty=25)
        self.db.insert("items", name="washer", qty=10)

        removed = self.db.delete("items", qty=10)
        self.assertEqual(removed, 2)
        self.assertEqual(
            (self.data_dir / "items.csv").read_text(),
            "name,qty\nnut,25\n",
        )

    def test_update_validates_columns_types_and_cleans_up_on_bad_header(
        self,
    ) -> None:
        self.db.insert("items", name="bolt", qty=10)
        with self.assertRaises(ValueError):
            self.db.update(
                "missing", where={"name": "bolt"}, values={"qty": 1}
            )
        with self.assertRaises(ValueError):
            self.db.update(
                "items", where={"bogus": "bolt"}, values={"qty": 1}
            )
        with self.assertRaises(ValueError):
            self.db.update(
                "items", where={"name": "bolt"}, values={"bogus": 1}
            )
        with self.assertRaises(TypeError):
            self.db.update(
                "items", where={"qty": "10"}, values={"qty": 1}
            )
        with self.assertRaises(TypeError):
            self.db.update(
                "items", where={"name": "bolt"}, values={"qty": "ten"}
            )
        with self.assertRaises(TypeError):
            self.db.update(
                "items", where={"name": "bolt"}, values={"qty": False}
            )

        (self.data_dir / "items.csv").write_text(
            "qty,name\n10,bolt\n", encoding="utf-8"
        )
        with self.assertRaises(ValueError):
            self.db.update(
                "items", where={"name": "bolt"}, values={"qty": 20}
            )
        # Failed rewrite must not leave temporary files behind.
        self.assertEqual(
            sorted(p.name for p in self.data_dir.iterdir()),
            ["_structure.csv", "items.csv"],
        )

    def test_methods_allow_columns_named_self_and_table(self) -> None:
        self.db.create_table(
            "notes", {"self": str, "table": str, "body": str}
        )
        self.db.insert("notes", self="a", table="t1", body="hello")
        count = self.db.update(
            "notes",
            where={"table": "t1"},
            values={"self": "b"},
        )
        self.assertEqual(count, 1)
        self.assertEqual(
            self.db.find_by("notes", self="b", table="t1"),
            [{"self": "b", "table": "t1", "body": "hello"}],
        )
        self.assertEqual(self.db.update_all("notes", table="t2"), 1)
        self.assertEqual(self.db.delete("notes", self="b", table="t2"), 1)
        self.assertEqual(self.db.find_by("notes"), [])

    def test_insert_many_validates_batch_before_writing(self) -> None:
        self.assertEqual(self.db.insert_many("items", []), 0)
        with self.assertRaises(ValueError):
            self.db.insert_many("missing", [{"name": "bolt", "qty": 1}])
        with self.assertRaises(TypeError):
            self.db.insert_many("items", {})  # type: ignore
        with self.assertRaises(TypeError):
            self.db.insert_many("items", "")  # type: ignore
        with self.assertRaises(TypeError):
            self.db.insert_many("items", [{"name": "bolt", "qty": 1}, "bad"])  # type: ignore
        with self.assertRaises(ValueError):
            self.db.insert_many(
                "items", [{"name": "bolt", "qty": 1}, {"name": "nut"}]
            )
        # Nothing was written when a later row in the batch failed.
        self.assertEqual(self.db.find_by("items"), [])

        count = self.db.insert_many(
            "items",
            [
                {"name": "bolt", "qty": 10},
                {"name": "nut", "qty": 25},
            ],
        )
        self.assertEqual(count, 2)
        self.assertEqual(
            (self.data_dir / "items.csv").read_text(),
            "name,qty\nbolt,10\nnut,25\n",
        )

    def test_multi_filter_and_special_characters_round_trip(self) -> None:
        self.db.create_table("notes", {"author": str, "body": str})
        self.db.insert(
            "notes",
            author="Knausgård",
            body='Line 1, with "quotes"\nLine 2',
        )
        self.db.insert("notes", author="García Márquez", body="Keep me")
        self.db.insert("notes", author="Knausgård", body="Drop me")

        updated = self.db.update(
            "notes",
            where={
                "author": "Knausgård",
                "body": 'Line 1, with "quotes"\nLine 2',
            },
            values={"body": 'Edited, "still quoted"\nLine 2'},
        )
        self.assertEqual(updated, 1)

        removed = self.db.delete(
            "notes", author="Knausgård", body="Drop me"
        )
        self.assertEqual(removed, 1)

        self.assertEqual(
            self.db.find_by("notes"),
            [
                {
                    "author": "Knausgård",
                    "body": 'Edited, "still quoted"\nLine 2',
                },
                {"author": "García Márquez", "body": "Keep me"},
            ],
        )

    def test_mutations_on_empty_table_return_zero(self) -> None:
        self.assertEqual(self.db.find_by("items"), [])
        self.assertEqual(
            self.db.update(
                "items", where={"name": "bolt"}, values={"qty": 1}
            ),
            0,
        )
        self.assertEqual(self.db.update_all("items", qty=1), 0)
        self.assertEqual(self.db.delete("items", name="bolt"), 0)
        self.assertEqual(self.db.delete_all("items"), 0)


if __name__ == "__main__":
    unittest.main()
