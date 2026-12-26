"""Unit tests for BIDBMS using generic tables (independent of library-app)."""

from __future__ import annotations

import re
import resource
import tempfile
import traceback
import unittest
from dataclasses import FrozenInstanceError
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal, localcontext
from pathlib import Path
from unittest import mock

from bidbms import (
    BIDBMS,
    TYPES,
    Column,
    IntegrityError,
    all_of,
    any_of,
    col,
    executor,
    fn,
)
from bidbms.aggregates import divide_numeric
from bidbms.types import ColumnDef


class TestBIDBMS(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name) / "db"
        self.db = BIDBMS(self.data_dir)
        self.db.create_table(
            "items",
            {"sku": "text", "name": "text", "qty": "int"},
            primary_key="sku",
        )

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
            "Query(_table='items', _joins=(), _filters=(('name', '=', 'bolt'),), "
            "_select=('*',), _order_by=(), _limit=None, _offset=None, "
            "_group_by=(), _aggregates=(), _having=())",
        )
        self.assertEqual(
            pending.sql(),
            ("SELECT * FROM items WHERE name = ?", ["bolt"]),
        )
        self.assertFalse(fresh.exists())
        with self.assertRaises(FileNotFoundError):
            pending.all()
        with self.assertRaises(ValueError):
            db.create_table("BadName", {"name": "text"}, primary_key="name")
        with self.assertRaises(TypeError):
            db.create_table("items", {"name": "text"})  # type: ignore[call-arg]
        self.assertFalse(fresh.exists())
        BIDBMS(fresh).create_table("items", {"name": "text"}, primary_key="name")
        self.assertEqual(pending.all(), [])

    def test_insert_and_query_see_tables_made_by_another_instance(
        self,
    ) -> None:
        reader = BIDBMS(self.data_dir)
        self.assertEqual(reader.table("items").select("*").all(), [])
        writer = BIDBMS(self.data_dir)
        writer.create_table("tags", {"label": "text"}, primary_key="label")
        row = reader.table("tags").insert(label="urgent")
        self.assertEqual(reader.table("tags").select("*").all(), [row])

    def test_accepts_a_string_path(self) -> None:
        db = BIDBMS(str(self.data_dir))
        self.assertEqual(db.table("items").select("*").all(), [])
        fresh = str(Path(self._tmp.name) / "str_db")
        str_db = BIDBMS(fresh)
        str_db.create_table("notes", {"body": "text"}, primary_key="body")
        row = str_db.table("notes").insert(body="hello")
        self.assertEqual(str_db.table("notes").select("*").all(), [row])

    def test_create_table_writes_structure_keys_and_header(self) -> None:
        self.assertEqual(
            (self.data_dir / "_structure.csv").read_text(),
            "table,column,type,nullable,default\n"
            "items,sku,text,false,\n"
            "items,name,text,false,\n"
            "items,qty,int,false,\n",
        )
        self.assertEqual(
            (self.data_dir / "_keys.csv").read_text(),
            "table,constraint,kind,position,column,ref_table,ref_column\n"
            "items,1,primary,1,sku,,\n",
        )
        self.assertEqual(
            (self.data_dir / "_sequences.csv").read_text(),
            "name,last_value,is_called\n",
        )
        self.assertEqual(
            (self.data_dir / "items.csv").read_text(), "sku,name,qty\n"
        )
        self.assertEqual(
            BIDBMS(self.data_dir).table("items").select("*").all(), []
        )

    def test_create_table_allows_user_tables_named_structure_and_keys(
        self,
    ) -> None:
        self.db.create_table(
            "structure", {"label": "text"}, primary_key="label"
        )
        self.db.create_table("keys", {"code": "text"}, primary_key="code")
        row = self.db.table("structure").insert(label="brick")
        self.assertEqual(self.db.table("structure").select("*").all(), [row])
        self.assertEqual(
            self.db.table("_structure")
            .where("table", "=", "structure")
            .select("*")
            .all(),
            [
                {
                    "table": "structure",
                    "column": "label",
                    "type": "text",
                    "nullable": False,
                    "default": None,
                }
            ],
        )

    def test_create_table_sees_tables_made_by_another_instance(
        self,
    ) -> None:
        other = BIDBMS(self.data_dir)
        other.create_table("tags", {"label": "text"}, primary_key="label")
        with self.assertRaises(ValueError):
            self.db.create_table("tags", {"name": "text"}, primary_key="name")
        self.assertEqual(
            BIDBMS(self.data_dir).table("tags").select("*").all(), []
        )

    def test_create_table_rejects_bad_tables_and_keys(self) -> None:
        bad = [
            ("items", {"name": "text"}, "name"),
            ("flags", {"active": bool}, "active"),
            ("scores", {"score": float}, "score"),
            ("_items", {"name": "text"}, "name"),
            ("_structure", {"name": "text"}, "name"),
            ("_keys", {"name": "text"}, "name"),
            ("_sequences", {"name": "text"}, "name"),
            ("../outside", {"name": "text"}, "name"),
            ("Items2", {"name": "text"}, "name"),
            ("empty", {}, "name"),
            ("notes", {"bad-name": "text"}, "bad-name"),
            ("from", {"name": "text"}, "name"),
            ("class", {"name": "text"}, "name"),
            ("notes", {"from": "text"}, "from"),
            ("notes", {"return": "text"}, "return"),
            ("notes", {"name": "text"}, ()),
            ("notes", {"name": "text"}, "missing"),
            ("notes", {"a": "text", "b": "text"}, ("a", "a")),
        ]
        for table, columns, pk in bad:
            with self.subTest(table=table, columns=columns, pk=pk):
                with self.assertRaises(ValueError):
                    self.db.create_table(table, columns, primary_key=pk)

        with self.assertRaises(TypeError):
            self.db.create_table("notes", {"a": "text"})  # type: ignore[call-arg]
        with self.assertRaises(TypeError):
            self.db.create_table(
                "notes",
                {"a": "text"},
                primary_key=None,  # type: ignore[arg-type]
            )
        with self.assertRaises(TypeError):
            self.db.create_table(
                "notes",
                {"a": "text"},
                primary_key=["a"],  # type: ignore[arg-type]
            )
        with self.assertRaises(TypeError):
            self.db.create_table(
                "notes",
                {"a": "text"},
                primary_key=(123,),  # type: ignore[arg-type]
            )
        self.assertFalse((self.data_dir.parent / "outside.csv").exists())
        self.assertEqual(
            (self.data_dir / "_structure.csv").read_text().count("\n"), 4
        )

    def test_create_table_rejects_bad_unique_constraints(self) -> None:
        with self.assertRaises(TypeError):
            self.db.create_table(
                "users",
                {"id": "int", "email": "text"},
                primary_key="id",
                unique="email",  # type: ignore[arg-type]
            )
        with self.assertRaises(TypeError):
            self.db.create_table(
                "users",
                {"id": "int", "a": "text", "b": "text"},
                primary_key="id",
                unique=("a", "b"),  # type: ignore[arg-type]
            )
        bad_unique = [
            ["missing"],
            [()],
            [("a", "a")],
        ]
        for unique in bad_unique:
            with self.subTest(unique=unique):
                with self.assertRaises(ValueError):
                    self.db.create_table(
                        "users",
                        {"id": "int", "email": "text", "a": "text", "b": "text"},
                        primary_key="id",
                        unique=unique,
                    )

    def test_system_tables_are_readable_and_refuse_writes(self) -> None:
        self.db.create_table(
            "users",
            {"id": "int", "email": "text", "handle": "text"},
            primary_key="id",
            unique=["email", ("email", "handle")],
        )
        rows = (
            self.db.table("_structure")
            .where("table", "=", "items")
            .select("*")
            .all()
        )
        self.assertEqual(
            rows,
            [
                {
                    "table": "items",
                    "column": "sku",
                    "type": "text",
                    "nullable": False,
                    "default": None,
                },
                {
                    "table": "items",
                    "column": "name",
                    "type": "text",
                    "nullable": False,
                    "default": None,
                },
                {
                    "table": "items",
                    "column": "qty",
                    "type": "int",
                    "nullable": False,
                    "default": None,
                },
            ],
        )
        key_rows = (
            self.db.table("_keys")
            .where("table", "=", "users")
            .select("constraint", "kind", "position", "column")
            .all()
        )
        self.assertEqual(
            key_rows,
            [
                {"constraint": 1, "kind": "primary", "position": 1, "column": "id"},
                {"constraint": 2, "kind": "unique", "position": 1, "column": "email"},
                {"constraint": 3, "kind": "unique", "position": 1, "column": "email"},
                {"constraint": 3, "kind": "unique", "position": 2, "column": "handle"},
            ],
        )

        for sys_table in ("_structure", "_keys", "_sequences"):
            with self.subTest(sys_table=sys_table):
                t = self.db.table(sys_table)
                with self.assertRaises(ValueError):
                    t.insert(table="x")
                with self.assertRaises(ValueError):
                    t.insert_many([{"table": "x"}])
                with self.assertRaises(ValueError):
                    t.where("table", "=", "items").update(table="y")
                with self.assertRaises(ValueError):
                    t.update_all(table="y")
                with self.assertRaises(ValueError):
                    t.where("table", "=", "items").delete()
                with self.assertRaises(ValueError):
                    t.delete_all()

    def test_create_table_refuses_an_existing_file(self) -> None:
        (self.data_dir / "tags.csv").write_text("label\nkept\n")
        with self.assertRaises(FileExistsError):
            self.db.create_table("tags", {"label": "text"}, primary_key="label")
        self.assertEqual(
            (self.data_dir / "tags.csv").read_text(), "label\nkept\n"
        )
        with self.assertRaises(ValueError):
            self.db.table("tags").select("*").all()

    def test_key_column_order_comes_from_position_not_row_order(
        self,
    ) -> None:
        self.db.create_table(
            "seats",
            {"seat": "int", "row": "text", "show": "text"},
            primary_key=("show", "row", "seat"),
        )
        keys = self.data_dir / "_keys.csv"
        seat_rows = [
            line for line in keys.read_text().splitlines()
            if line.startswith("seats,")
        ]
        self.assertEqual(
            seat_rows,
            [
                "seats,1,primary,1,show,,",
                "seats,1,primary,2,row,,",
                "seats,1,primary,3,seat,,",
            ],
        )
        # Rows in a CSV have no order that means anything; position does.
        other = [
            line for line in keys.read_text().splitlines()
            if not line.startswith("seats,")
        ]
        keys.write_text("\n".join([*other, *reversed(seat_rows)]) + "\n")
        seats = self.db.table("seats")
        seats.insert(seat=1, row="A", show="matinee")
        with self.assertRaisesRegex(
            IntegrityError,
            r"Duplicate primary key: show='matinee', row='A', seat=1",
        ):
            seats.insert(seat=1, row="A", show="matinee")

    def test_insert_appends_and_where_filters(self) -> None:
        items = self.db.table("items")
        bolt = items.insert(sku="B1", name="bolt", qty=10)
        nut = items.insert(sku="N1", name="nut", qty=25)
        self.assertEqual(bolt, {"sku": "B1", "name": "bolt", "qty": 10})
        self.assertEqual(
            (self.data_dir / "items.csv").read_text(),
            "sku,name,qty\nB1,bolt,10\nN1,nut,25\n",
        )
        self.assertEqual(items.select("*").all(), [bolt, nut])
        self.assertEqual(items.where("qty", "=", 25).select("*").all(), [nut])
        self.assertEqual(
            items.where("name", "=", "bolt")
            .where("qty", "=", 25)
            .select("*")
            .all(),
            [],
        )

    def test_primary_key_enforced_single_and_composite(self) -> None:
        items = self.db.table("items")
        items.insert(sku="B1", name="bolt", qty=10)
        with self.assertRaisesRegex(
            IntegrityError, r"Duplicate primary key: sku='B1'"
        ):
            items.insert(sku="B1", name="other", qty=1)
        # IntegrityError is also a ValueError subclass.
        self.assertTrue(issubclass(IntegrityError, ValueError))

        self.db.create_table(
            "flights",
            {
                "airline": "text",
                "flight_no": "int",
                "date": "text",
                "gate": "text",
            },
            primary_key=("airline", "flight_no", "date"),
        )
        self.assertEqual(
            self.db.table("_keys")
            .where("table", "=", "flights")
            .select("kind", "position", "column")
            .all(),
            [
                {"kind": "primary", "position": 1, "column": "airline"},
                {"kind": "primary", "position": 2, "column": "flight_no"},
                {"kind": "primary", "position": 3, "column": "date"},
            ],
        )
        flights = self.db.table("flights")
        flights.insert(
            airline="UA", flight_no=1234, date="2026-12-12", gate="B4"
        )
        # Same airline + flight_no on a different day is distinct.
        flights.insert(
            airline="UA", flight_no=1234, date="2026-12-13", gate="B5"
        )
        # Exact composite repeat is rejected.
        with self.assertRaisesRegex(
            IntegrityError,
            r"Duplicate primary key: airline='UA', flight_no=1234, date='2026-12-12'",
        ):
            flights.insert(
                airline="UA", flight_no=1234, date="2026-12-12", gate="C1"
            )
        self.assertEqual(len(flights.select("*").all()), 2)

    def test_unique_constraints_single_composite_and_overlapping(self) -> None:
        self.db.create_table(
            "users",
            {
                "id": "int",
                "email": "text",
                "org": "text",
                "handle": "text",
                "badge": "int",
            },
            primary_key="id",
            unique=["email", ("org", "handle"), ("org", "badge")],
        )
        users = self.db.table("users")
        users.insert(
            id=1, email="a@example.com", org="acme", handle="alex", badge=10
        )
        # Same handle in a different org is fine.
        users.insert(
            id=2, email="b@example.com", org="beta", handle="alex", badge=10
        )
        # Duplicate single-column unique.
        with self.assertRaisesRegex(
            IntegrityError, r"Duplicate unique key: email='a@example\.com'"
        ):
            users.insert(
                id=3,
                email="a@example.com",
                org="acme",
                handle="sam",
                badge=11,
            )
        # Duplicate first composite unique.
        with self.assertRaisesRegex(
            IntegrityError,
            r"Duplicate unique key: org='acme', handle='alex'",
        ):
            users.insert(
                id=3,
                email="c@example.com",
                org="acme",
                handle="alex",
                badge=12,
            )
        # Duplicate second (overlapping on org) composite unique.
        with self.assertRaisesRegex(
            IntegrityError, r"Duplicate unique key: org='acme', badge=10"
        ):
            users.insert(
                id=3,
                email="c@example.com",
                org="acme",
                handle="sam",
                badge=10,
            )
        self.assertEqual(len(users.select("*").all()), 2)

    def test_insert_many_rejects_intra_batch_and_existing_duplicates(
        self,
    ) -> None:
        self.db.create_table(
            "accounts",
            {"id": "int", "email": "text"},
            primary_key="id",
            unique=["email"],
        )
        accounts = self.db.table("accounts")
        accounts.insert(id=1, email="a@example.com")

        # Duplicate PK inside batch writes nothing.
        with self.assertRaisesRegex(
            IntegrityError, r"Duplicate primary key: id=2"
        ):
            accounts.insert_many(
                [
                    {"id": 2, "email": "b@example.com"},
                    {"id": 2, "email": "c@example.com"},
                ]
            )
        # Duplicate unique inside batch writes nothing.
        with self.assertRaisesRegex(
            IntegrityError, r"Duplicate unique key: email='b@example\.com'"
        ):
            accounts.insert_many(
                [
                    {"id": 2, "email": "b@example.com"},
                    {"id": 3, "email": "b@example.com"},
                ]
            )
        # Duplicate against existing row writes nothing.
        with self.assertRaisesRegex(
            IntegrityError, r"Duplicate primary key: id=1"
        ):
            accounts.insert_many(
                [
                    {"id": 2, "email": "b@example.com"},
                    {"id": 1, "email": "c@example.com"},
                ]
            )
        with self.assertRaisesRegex(
            IntegrityError, r"Duplicate unique key: email='a@example\.com'"
        ):
            accounts.insert_many(
                [
                    {"id": 2, "email": "b@example.com"},
                    {"id": 3, "email": "a@example.com"},
                ]
            )
        self.assertEqual(
            accounts.select("*").all(), [{"id": 1, "email": "a@example.com"}]
        )

    def test_update_enforces_primary_key_and_unique_constraints(
        self,
    ) -> None:
        self.db.create_table(
            "accounts",
            {"id": "int", "org": "text", "email": "text", "code": "int"},
            primary_key="id",
            unique=["email", ("org", "code")],
        )
        accounts = self.db.table("accounts")
        accounts.insert(id=1, org="acme", email="a@example.com", code=10)
        accounts.insert(id=2, org="acme", email="b@example.com", code=20)
        before = (self.data_dir / "accounts.csv").read_text()

        # Updating a primary key to collide with another row fails.
        with self.assertRaisesRegex(
            IntegrityError, r"Duplicate primary key: id=2"
        ):
            accounts.where("id", "=", 1).update(id=2)

        # Updating two rows to the same primary key fails.
        with self.assertRaisesRegex(
            IntegrityError, r"Duplicate primary key: id=99"
        ):
            accounts.update_all(id=99)

        # Updating a row to another row's unique value fails.
        with self.assertRaisesRegex(
            IntegrityError, r"Duplicate unique key: email='b@example\.com'"
        ):
            accounts.where("id", "=", 1).update(email="b@example.com")

        # Updating two rows to the same unique value fails.
        with self.assertRaisesRegex(
            IntegrityError, r"Duplicate unique key: email='same@example\.com'"
        ):
            accounts.update_all(email="same@example.com")

        # Updating a composite unique to collide fails.
        with self.assertRaisesRegex(
            IntegrityError, r"Duplicate unique key: org='acme', code=20"
        ):
            accounts.where("id", "=", 1).update(code=20)

        # File is byte-identical and no temp files remain after refused updates.
        self.assertEqual((self.data_dir / "accounts.csv").read_text(), before)
        self.assertEqual(
            sorted(p.name for p in self.data_dir.iterdir()),
            [
                "_keys.csv",
                "_sequences.csv",
                "_structure.csv",
                "accounts.csv",
                "items.csv",
            ],
        )

        # Updating a primary key to an unused value succeeds (e.g. fixing a typo).
        self.assertEqual(accounts.where("id", "=", 1).update(id=10), 1)
        self.assertEqual(
            accounts.where("id", "=", 10).select("id", "email").all(),
            [{"id": 10, "email": "a@example.com"}],
        )
        # Updating a row to its own existing key/unique value succeeds.
        self.assertEqual(
            accounts.where("id", "=", 10).update(id=10, email="a@example.com"),
            1,
        )
        # Updating 0 matching rows succeeds even if the value exists elsewhere.
        self.assertEqual(
            accounts.where("id", "=", 999).update(id=2, email="b@example.com"),
            0,
        )
        # Multi-row update on part of a composite unique that stays distinct succeeds.
        self.assertEqual(accounts.update_all(org="beta"), 2)
        self.assertEqual(
            accounts.select("id", "org", "code").all(),
            [
                {"id": 10, "org": "beta", "code": 10},
                {"id": 2, "org": "beta", "code": 20},
            ],
        )

    def test_empty_string_round_trips_as_quoted_empty_cell(self) -> None:
        self.db.create_table(
            "notes", {"title": "text", "tag": "text"}, primary_key="title"
        )
        notes = self.db.table("notes")
        row = notes.insert(title="first", tag="")
        self.assertEqual(
            (self.data_dir / "notes.csv").read_text(),
            'title,tag\nfirst,""\n',
        )
        self.assertEqual(notes.where("tag", "=", "").select("*").all(), [row])

    def test_insert_rejects_bad_rows_without_writing(self) -> None:
        bad = [
            ({"sku": "N1", "name": "nut"}, ValueError),
            ({"sku": "N1", "name": "nut", "qty": 5, "bogus": 1}, ValueError),
            ({"sku": "N1", "name": "nut", "qty": "five"}, TypeError),
            ({"sku": "N1", "name": "nut", "qty": True}, TypeError),
        ]
        for values, error in bad:
            with self.subTest(values=values):
                with self.assertRaises(error):
                    self.db.table("items").insert(**values)
        with self.assertRaises(ValueError):
            self.db.table("items").where("name", "=", "bolt").insert(
                sku="B1", name="bolt", qty=1
            )
        self.assertEqual(
            (self.data_dir / "items.csv").read_text(), "sku,name,qty\n"
        )

    def test_query_refuses_a_header_that_differs_from_structure(
        self,
    ) -> None:
        (self.data_dir / "items.csv").write_text(
            "qty,name,sku\n10,bolt,B1\n", encoding="utf-8"
        )
        with self.assertRaises(ValueError):
            self.db.table("items").where("name", "=", "bolt").select("*").all()

    def test_table_and_where_validate_lazily_and_stay_immutable(
        self,
    ) -> None:
        items = self.db.table("items")
        items.insert(sku="B1", name="bolt", qty=10)
        items.insert(sku="B2", name="bolt", qty=20)
        items.insert(sku="N1", name="nut", qty=10)

        missing = self.db.table("missing").select("*")
        bad_col = items.where("bogus", "=", "x")
        bad_between = items.where("qty", "between", (1, 5))
        bad_regex = items.where("name", "~", "b.*")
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
        with self.assertRaisesRegex(ValueError, "Unsupported operator"):
            bad_between.select("*").all()
        with self.assertRaisesRegex(ValueError, "Unsupported operator"):
            bad_regex.select("*").all()
        with self.assertRaises(TypeError):
            bad_str.select("*").all()
        with self.assertRaises(TypeError):
            bad_bool.select("*").all()

        bolts = items.where("name", "=", "bolt")
        ten_bolts = bolts.where("qty", "=", 10)
        self.assertEqual(len(items.select("*").all()), 3)
        self.assertEqual(len(bolts.select("*").all()), 2)
        self.assertEqual(
            ten_bolts.select("*").all(),
            [{"sku": "B1", "name": "bolt", "qty": 10}],
        )
        with self.assertRaises(FrozenInstanceError):
            bolts._filters = ()  # type: ignore[misc]
        self.assertEqual(
            repr(bolts),
            "Query(_table='items', _joins=(), _filters=(('name', '=', 'bolt'),), "
            "_select=None, _order_by=(), _limit=None, _offset=None, "
            "_group_by=(), _aggregates=(), _having=())",
        )

    def test_update_rewrites_matching_rows_and_preserves_order_and_mode(
        self,
    ) -> None:
        items = self.db.table("items")
        items.insert(sku="B1", name="bolt", qty=10)
        items.insert(sku="N1", name="nut", qty=25)
        items.insert(sku="B2", name="bolt", qty=5)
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
            "sku,name,qty\nB1,hex bolt,99\nN1,nut,25\nB2,hex bolt,99\n",
        )
        self.assertEqual(items.where("name", "=", "nut").update(qty=25), 1)
        self.assertEqual(items.where("name", "=", "washer").update(qty=1), 0)
        self.assertEqual(
            sorted(p.name for p in self.data_dir.iterdir()),
            ["_keys.csv", "_sequences.csv", "_structure.csv", "items.csv"],
        )

    def test_update_all_and_delete_all_enforce_filter_rules(self) -> None:
        items = self.db.table("items")
        items.insert(sku="B1", name="bolt", qty=10)
        items.insert(sku="N1", name="nut", qty=25)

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
            [
                {"sku": "B1", "name": "bolt", "qty": 0},
                {"sku": "N1", "name": "nut", "qty": 0},
            ],
        )
        self.assertEqual(items.delete_all(), 2)
        self.assertEqual(
            (self.data_dir / "items.csv").read_text(), "sku,name,qty\n"
        )
        self.assertEqual(items.delete_all(), 0)

    def test_delete_removes_only_matching_rows(self) -> None:
        items = self.db.table("items")
        items.insert(sku="B1", name="bolt", qty=10)
        items.insert(sku="N1", name="nut", qty=25)
        items.insert(sku="W1", name="washer", qty=10)

        removed = items.where("qty", "=", 10).delete()
        self.assertEqual(removed, 2)
        self.assertEqual(
            (self.data_dir / "items.csv").read_text(),
            "sku,name,qty\nN1,nut,25\n",
        )

    def test_update_validates_columns_types_and_cleans_up_on_bad_header(
        self,
    ) -> None:
        items = self.db.table("items")
        items.insert(sku="B1", name="bolt", qty=10)
        with self.assertRaises(ValueError):
            items.where("name", "=", "bolt").update(bogus=1)
        with self.assertRaises(TypeError):
            items.where("name", "=", "bolt").update(qty="ten")
        with self.assertRaises(TypeError):
            items.where("name", "=", "bolt").update(qty=False)

        (self.data_dir / "items.csv").write_text(
            "qty,name,sku\n10,bolt,B1\n", encoding="utf-8"
        )
        with self.assertRaises(ValueError):
            items.where("name", "=", "bolt").update(qty=20)
        self.assertEqual(
            sorted(p.name for p in self.data_dir.iterdir()),
            ["_keys.csv", "_sequences.csv", "_structure.csv", "items.csv"],
        )

    def test_insert_and_update_allow_column_named_self(self) -> None:
        self.db.create_table(
            "notes", {"id": "int", "self": "text", "body": "text"}, primary_key="id"
        )
        notes = self.db.table("notes")
        notes.insert(id=1, self="a", body="hello")
        count = notes.where("body", "=", "hello").update(self="b")
        self.assertEqual(count, 1)
        self.assertEqual(
            notes.select("*").all(), [{"id": 1, "self": "b", "body": "hello"}]
        )

    def test_insert_many_validates_batch_before_writing(self) -> None:
        items = self.db.table("items")
        self.assertEqual(items.insert_many([]), 0)
        with self.assertRaises(ValueError):
            items.where("name", "=", "bolt").insert_many(
                [{"sku": "B1", "name": "bolt", "qty": 1}]
            )
        with self.assertRaises(TypeError):
            items.insert_many({})  # type: ignore
        with self.assertRaises(TypeError):
            items.insert_many("")  # type: ignore
        with self.assertRaises(TypeError):
            items.insert_many(
                [{"sku": "B1", "name": "bolt", "qty": 1}, "bad"]  # type: ignore
            )
        with self.assertRaises(ValueError):
            items.insert_many(
                [{"sku": "B1", "name": "bolt", "qty": 1}, {"sku": "N1", "name": "nut"}]
            )
        self.assertEqual(items.select("*").all(), [])

        count = items.insert_many(
            [
                {"sku": "B1", "name": "bolt", "qty": 10},
                {"sku": "N1", "name": "nut", "qty": 25},
            ]
        )
        self.assertEqual(count, 2)
        self.assertEqual(
            (self.data_dir / "items.csv").read_text(),
            "sku,name,qty\nB1,bolt,10\nN1,nut,25\n",
        )

    def test_insert_many_that_runs_out_of_space_adds_no_rows(self) -> None:
        items = self.db.table("items")
        items.insert(sku="A1", name="Bolt", qty=20)
        path = self.data_dir / "items.csv"
        # The operating system stops the write part way, as a full disk does.
        soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
        resource.setrlimit(
            resource.RLIMIT_FSIZE, (path.stat().st_size + 10_000, hard)
        )
        try:
            with self.assertRaises(OSError):
                items.insert_many(
                    {"sku": f"B{n}", "name": "x" * 100, "qty": n}
                    for n in range(1_000)
                )
        finally:
            resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))
        self.assertEqual(path.read_text(), "sku,name,qty\nA1,Bolt,20\n")

    def test_chained_where_and_special_characters_round_trip(
        self,
    ) -> None:
        self.db.create_table(
            "notes",
            {"id": "int", "author": "text", "body": "text"},
            primary_key="id",
        )
        notes = self.db.table("notes")
        notes.insert(
            id=1,
            author="Knausgård",
            body='Line 1, with "quotes"\nLine 2',
        )
        notes.insert(id=2, author="García Márquez", body="Keep me")
        notes.insert(id=3, author="Knausgård", body="Drop me")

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
                    "id": 1,
                    "author": "Knausgård",
                    "body": 'Edited, "still quoted"\nLine 2',
                },
                {"id": 2, "author": "García Márquez", "body": "Keep me"},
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
        items.insert(sku="B1", name="bolt", qty=10)
        items.insert(sku="N1", name="nut", qty=25)

        with self.assertRaisesRegex(ValueError, r"select\('\*'\)"):
            items.all()
        with self.assertRaisesRegex(ValueError, r"select\('\*'\)"):
            items.where("qty", "=", 25).all()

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

        names_only = items.where("qty", "=", 25).select("name")
        self.assertEqual(names_only.all(), [{"name": "nut"}])
        self.assertEqual(
            items.select("name").where("qty", "=", 25).all(),
            [{"name": "nut"}],
        )
        reordered = items.select("qty", "name").where("name", "=", "bolt").all()
        self.assertEqual(reordered, [{"qty": 10, "name": "bolt"}])
        self.assertEqual(list(reordered[0]), ["qty", "name"])

        with self.assertRaises(ValueError):
            items.all()
        all_cols = names_only.select("*")
        self.assertEqual(names_only.all(), [{"name": "nut"}])
        self.assertEqual(
            all_cols.all(), [{"sku": "N1", "name": "nut", "qty": 25}]
        )
        self.assertEqual(
            repr(names_only),
            "Query(_table='items', _joins=(), _filters=(('qty', '=', 25),), "
            "_select=('name',), _order_by=(), _limit=None, _offset=None, "
            "_group_by=(), _aggregates=(), _having=())",
        )
        self.assertEqual(
            repr(all_cols),
            "Query(_table='items', _joins=(), _filters=(('qty', '=', 25),), "
            "_select=('*',), _order_by=(), _limit=None, _offset=None, "
            "_group_by=(), _aggregates=(), _having=())",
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
        with self.assertRaisesRegex(ValueError, r"sql\(\) requires \.select"):
            items.sql()
        with self.assertRaises(ValueError):
            items.select().sql()
        with self.assertRaises(TypeError):
            items.select(123).sql()  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            items.select("*", "name").sql()
        with self.assertRaisesRegex(ValueError, r"all\(\) requires \.select"):
            items.all()

    def test_write_methods_refuse_select(self) -> None:
        items = self.db.table("items")
        items.insert(sku="B1", name="bolt", qty=10)
        selected = items.select("name")
        filtered_selected = items.where("name", "=", "bolt").select("name")

        with self.assertRaises(ValueError):
            selected.insert(sku="N1", name="nut", qty=5)
        with self.assertRaises(ValueError):
            selected.insert_many([{"sku": "N1", "name": "nut", "qty": 5}])
        with self.assertRaises(ValueError):
            filtered_selected.update(qty=20)
        with self.assertRaises(ValueError):
            selected.update_all(qty=20)
        with self.assertRaises(ValueError):
            filtered_selected.delete()
        with self.assertRaises(ValueError):
            selected.delete_all()

    def _seq_state(self, name: str) -> tuple[int, bool]:
        [row] = (
            self.db.table("_sequences")
            .where("name", "=", name)
            .select("last_value", "is_called")
            .all()
        )
        return row["last_value"], row["is_called"]

    def test_create_sequence_next_current_and_set(self) -> None:
        fresh = self.data_dir.parent / "fresh"
        BIDBMS(fresh).sequence("item_numbers")
        self.assertFalse(fresh.exists())

        items = self.db.create_sequence("item_numbers")
        invoices = self.db.create_sequence("invoices", start=1000)
        self.assertEqual(
            self.db.table("_sequences").select("*").all(),
            [
                {
                    "name": "item_numbers",
                    "last_value": 1,
                    "is_called": False,
                },
                {
                    "name": "invoices",
                    "last_value": 1000,
                    "is_called": False,
                },
            ],
        )
        with self.assertRaisesRegex(
            ValueError, "Sequence has not been called yet: item_numbers"
        ):
            items.current()
        with self.assertRaisesRegex(
            ValueError, "Sequence has not been called yet: invoices"
        ):
            invoices.current()

        self.assertEqual([items.next(), items.next()], [1, 2])
        self.assertEqual(items.current(), 2)
        self.assertEqual(invoices.next(), 1000)
        self.assertEqual(invoices.current(), 1000)
        self.assertEqual(self.db.sequence("item_numbers").next(), 3)
        self.assertEqual(items.current(), 3)

        # set() sets last_value with is_called=true (next() returns value + 1).
        items.set(50)
        self.assertEqual(items.current(), 50)
        self.assertEqual(items.next(), 51)
        items.set(0)
        self.assertEqual(items.current(), 0)
        self.assertEqual(items.next(), 1)

        with self.assertRaises(ValueError):
            self.db.create_sequence("item_numbers")
        with self.assertRaises(ValueError):
            self.db.create_sequence("Bad-Name")
        for start in ("1", True):
            with self.subTest(start=start):
                with self.assertRaises(TypeError):
                    self.db.create_sequence("other", start=start)  # type: ignore[arg-type]
        for bad_val in ("5", True):
            with self.subTest(bad_val=bad_val):
                with self.assertRaises(TypeError):
                    items.set(bad_val)  # type: ignore[arg-type]
        with self.assertRaisesRegex(ValueError, "Unknown sequence: missing"):
            self.db.sequence("missing").next()
        with self.assertRaisesRegex(ValueError, "Unknown sequence: missing"):
            self.db.sequence("missing").current()
        with self.assertRaisesRegex(ValueError, "Unknown sequence: missing"):
            self.db.sequence("missing").set(1)

    def test_default_hands_out_next_free_number(self) -> None:
        items = self.db.create_sequence("item_numbers")
        self.db.create_table(
            "books",
            {"id": Column("int", default=items), "title": "text"},
            primary_key="id",
            unique=["title"],
        )
        self.assertIn(
            "books,id,int,false,nextval(item_numbers)\n",
            (self.data_dir / "_structure.csv").read_text(),
        )
        books = self.db.table("books")

        def ids() -> list[int]:
            return [row["id"] for row in books.select("id").all()]

        books.insert_many([{"title": f"book {i}"} for i in range(1, 13)])
        self.assertEqual(ids(), list(range(1, 13)))
        self.assertEqual(self._seq_state("item_numbers"), (12, True))
        self.assertEqual(items.current(), 12)

        # A supplied number is checked by the keys only and never moves the counter.
        books.where("id", "=", 5).delete()
        self.assertEqual(
            books.insert(id=5, title="book 5 again"),
            {"id": 5, "title": "book 5 again"},
        )
        self.assertEqual(self._seq_state("item_numbers"), (12, True))
        with self.assertRaisesRegex(
            IntegrityError, "Duplicate primary key: id=5"
        ):
            books.insert(id=5, title="taken")

        # A large supplied number does not move the counter either.
        books.insert(id=1000, title="far")
        self.assertEqual(self._seq_state("item_numbers"), (12, True))

        # set(4) -> next candidate is 5, skipping 5..12 to 13.
        items.set(4)
        self.assertEqual(books.insert(title="thirteen")["id"], 13)
        self.assertEqual(self._seq_state("item_numbers"), (13, True))

        # Reaching a supplied number skips past it (999, then 1001).
        items.set(998)
        books.insert_many([{"title": "a"}, {"title": "b"}])
        self.assertEqual(ids()[-2:], [999, 1001])
        self.assertEqual(self._seq_state("item_numbers"), (1001, True))

    def test_static_column_defaults_and_csv_round_trip(self) -> None:
        items = self.db.create_sequence("item_numbers")
        self.db.create_table(
            "books",
            {
                "id": Column("int", default=items),
                "title": "text",
                "copy": Column("int", default=1),
                "lent_at": Column("text", default=""),
                "note": Column("text", default="O'Brien's, shelf"),
            },
            primary_key="id",
            unique=[("title", "copy")],
        )
        structure_text = (self.data_dir / "_structure.csv").read_text()
        self.assertIn(
            "books,id,int,false,nextval(item_numbers)\n", structure_text
        )
        self.assertIn("books,title,text,false,\n", structure_text)
        self.assertIn("books,copy,int,false,1\n", structure_text)
        self.assertIn("books,lent_at,text,false,''\n", structure_text)
        self.assertIn(
            'books,note,text,false,"\'O\'\'Brien\'\'s, shelf\'"\n',
            structure_text,
        )

        # Read back through a fresh BIDBMS instance to verify CSV parsing.
        books = BIDBMS(self.data_dir).table("books")
        first = books.insert(title="Lonesome Dove")
        self.assertEqual(
            first,
            {
                "id": 1,
                "title": "Lonesome Dove",
                "copy": 1,
                "lent_at": "",
                "note": "O'Brien's, shelf",
            },
        )
        # Static default participates in unique check (omitting copy -> 1 clashes).
        with self.assertRaisesRegex(
            IntegrityError,
            r"Duplicate unique key: title='Lonesome Dove', copy=1",
        ):
            books.insert(title="Lonesome Dove")
        self.assertEqual(items.current(), 1)

        # Explicit value overrides static default.
        second = books.insert(
            title="Lonesome Dove", copy=2, lent_at="2026-12-05", note="ok"
        )
        self.assertEqual(second["id"], 2)
        self.assertEqual(second["copy"], 2)
        self.assertEqual(second["lent_at"], "2026-12-05")
        self.assertEqual(second["note"], "ok")

        # Required column (blank default) is still refused when missing.
        with self.assertRaisesRegex(ValueError, "Missing columns"):
            books.insert(copy=3)

        # A literal string default looking like nextval(...) stays a string.
        self.db.create_table(
            "labels",
            {"code": "text", "tag": Column("text", default="nextval(fake)")},
            primary_key="code",
        )
        self.assertEqual(
            BIDBMS(self.data_dir).table("labels").insert(code="L1"),
            {"code": "L1", "tag": "nextval(fake)"},
        )

    def test_insert_many_fills_around_supplied_numbers_in_row_order(
        self,
    ) -> None:
        items = self.db.create_sequence("item_numbers")
        self.db.create_table(
            "books",
            {"id": Column("int", default=items), "title": "text"},
            primary_key="id",
            unique=["title"],
        )
        books = self.db.table("books")
        self.assertEqual(
            books.insert_many(
                [{"title": "a"}, {"id": 2, "title": "b"}, {"title": "c"}]
            ),
            3,
        )
        self.assertEqual(
            books.select("*").all(),
            [
                {"id": 1, "title": "a"},
                {"id": 2, "title": "b"},
                {"id": 3, "title": "c"},
            ],
        )
        self.assertEqual(self._seq_state("item_numbers"), (3, True))

    def test_refused_inserts_leave_the_counter(self) -> None:
        items = self.db.create_sequence("item_numbers")
        self.db.create_table(
            "accounts",
            {
                "id": Column("int", default=items),
                "email": "text",
                "name": "text",
            },
            primary_key="id",
            unique=["email"],
        )
        accounts = self.db.table("accounts")
        self.assertEqual(
            accounts.insert(email="a@example.com", name="Alex")["id"], 1
        )
        with self.assertRaises(TypeError):
            accounts.insert(email="b@example.com", name=123)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            accounts.insert(email="b@example.com")
        with self.assertRaises(IntegrityError):
            accounts.insert(email="a@example.com", name="Dup")
        with self.assertRaises(IntegrityError):
            accounts.insert_many(
                [
                    {"email": "b@example.com", "name": "Bea"},
                    {"email": "a@example.com", "name": "Dup"},
                ]
            )
        self.assertEqual(self._seq_state("item_numbers"), (1, True))
        self.assertEqual(
            accounts.insert(email="b@example.com", name="Bea")["id"], 2
        )

    def test_one_sequence_can_fill_columns_in_two_tables(self) -> None:
        tickets = self.db.create_sequence("ticket_numbers")
        for table in ("repairs", "returns"):
            self.db.create_table(
                table,
                {"ticket": Column("int", default=tickets), "note": "text"},
                primary_key="ticket",
                unique=["note"],
            )
        repairs = self.db.table("repairs")
        returns = self.db.table("returns")
        self.assertEqual(repairs.insert(note="spine")["ticket"], 1)
        self.assertEqual(returns.insert(note="late")["ticket"], 2)
        self.assertEqual(repairs.insert(note="cover")["ticket"], 3)

    def test_column_with_a_sequence_default_can_be_updated(self) -> None:
        numbers = self.db.create_sequence("ticket_numbers")
        self.db.create_table(
            "tickets",
            {"code": "text", "ticket_no": Column("int", default=numbers)},
            primary_key="code",
        )
        tickets = self.db.table("tickets")
        self.assertEqual(
            tickets.insert(code="T-A"), {"code": "T-A", "ticket_no": 1}
        )
        self.assertEqual(
            tickets.where("code", "=", "T-A").update(ticket_no=2), 1
        )
        # 2 is now taken in the column, so the default skips it.
        self.assertEqual(tickets.insert(code="T-B")["ticket_no"], 3)

    def test_sequence_default_requires_unique_on_other_columns(self) -> None:
        ids = self.db.create_sequence("ids")
        # A primary key filled from a sequence needs a unique rule on other columns.
        for unique in (None, ["id"], [("id", "title")]):
            with self.subTest(unique=unique):
                with self.assertRaisesRegex(
                    ValueError, "columns other than id"
                ):
                    self.db.create_table(
                        "books",
                        {"id": Column("int", default=ids), "title": "text"},
                        primary_key="id",
                        unique=unique,
                    )
        bad_columns: list[tuple[dict[str, str | Column], type[Exception]]] = [
            ({"id": Column("int", default="ids"), "kind": "text"}, TypeError),
            ({"id": Column("int", default=True), "kind": "text"}, TypeError),
            ({"id": "int", "kind": Column("text", default=123)}, TypeError),
            ({"id": "int", "kind": Column("text", default=ids)}, TypeError),
            (
                {
                    "id": Column("int", default=self.db.sequence("missing")),
                    "kind": "text",
                },
                ValueError,
            ),
        ]
        for cols, error in bad_columns:
            with self.subTest(cols=cols):
                with self.assertRaises(error):
                    self.db.create_table(
                        "events",
                        cols,
                        primary_key="id",
                        unique=["kind"],
                    )
        self.assertFalse((self.data_dir / "events.csv").exists())

    def test_counter_is_written_before_append_so_crash_leaves_gap(
        self,
    ) -> None:
        ids = self.db.create_sequence("order_ids")
        self.db.create_table(
            "orders",
            {"id": Column("int", default=ids), "item": "text"},
            primary_key="id",
            unique=["item"],
        )
        orders = self.db.table("orders")
        self.assertEqual(orders.insert(item="first")["id"], 1)

        real_open = open

        def fail_on_orders_append(file, mode="r", *args, **kwargs):
            if Path(file).name == "orders.csv" and mode == "a":
                raise OSError("Simulated crash after updating _sequences.csv")
            return real_open(file, mode, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=fail_on_orders_append):
            with self.assertRaises(OSError):
                orders.insert(item="crashed")

        # The counter already moved to 2 (called), leaving a gap at 2.
        self.assertEqual(self._seq_state("order_ids"), (2, True))
        self.assertEqual(ids.current(), 2)
        self.assertEqual(
            orders.insert(item="after_crash"), {"id": 3, "item": "after_crash"}
        )
        self.assertEqual(
            orders.select("*").all(),
            [{"id": 1, "item": "first"}, {"id": 3, "item": "after_crash"}],
        )

    def _seed_items(self) -> None:
        self.db.table("items").insert_many(
            [
                {"sku": "A1", "name": "Bolt (10mm)", "qty": 20},
                {"sku": "A2", "name": "bolt (6mm)", "qty": 5},
                {"sku": "B1", "name": "Nut", "qty": 30},
                {"sku": "B2", "name": "Washer", "qty": 5},
                {"sku": "C1", "name": "Screw.M4", "qty": 15},
            ]
        )

    def test_where_comparison_set_and_like_operators(self) -> None:
        self._seed_items()
        items = self.db.table("items")

        self.assertEqual(
            [r["sku"] for r in items.where("qty", "!=", 5).select("sku").all()],
            ["A1", "B1", "C1"],
        )
        self.assertEqual(
            [r["sku"] for r in items.where("qty", "<", 15).select("sku").all()],
            ["A2", "B2"],
        )
        self.assertEqual(
            [r["sku"] for r in items.where("qty", "<=", 15).select("sku").all()],
            ["A2", "B2", "C1"],
        )
        self.assertEqual(
            [r["sku"] for r in items.where("qty", ">", 15).select("sku").all()],
            ["A1", "B1"],
        )
        self.assertEqual(
            [r["sku"] for r in items.where("qty", ">=", 15).select("sku").all()],
            ["A1", "B1", "C1"],
        )

        # IN / NOT IN snapshot mutable lists and handle empty sets cleanly.
        wanted = ["A1", "C1"]
        q_in = items.where("sku", "in", wanted).select("sku")
        wanted.append("B1")
        self.assertEqual([r["sku"] for r in q_in.all()], ["A1", "C1"])
        self.assertEqual(
            [
                r["sku"]
                for r in items.where("qty", "not in", [5, 30])
                .select("sku")
                .all()
            ],
            ["A1", "C1"],
        )
        self.assertEqual(items.where("qty", "in", []).select("sku").all(), [])
        self.assertEqual(
            len(items.where("qty", "not in", []).select("sku").all()), 5
        )

        # LIKE is case-sensitive and escapes regex characters like '.' and '('.
        self.assertEqual(
            [
                r["sku"]
                for r in items.where("name", "like", "Bolt%")
                .select("sku")
                .all()
            ],
            ["A1"],
        )
        self.assertEqual(
            [
                r["sku"]
                for r in items.where("name", "ilike", "bolt%")
                .select("sku")
                .all()
            ],
            ["A1", "A2"],
        )
        self.assertEqual(
            [
                r["sku"]
                for r in items.where("name", "like", "Screw.M_")
                .select("sku")
                .all()
            ],
            ["C1"],
        )
        self.assertEqual(
            items.where("name", "like", "ScrewXM4").select("sku").all(), []
        )

        # Uppercase operator names work the same as lowercase.
        self.assertEqual(
            [
                r["sku"]
                for r in items.where("sku", "IN", ["A1", "C1"])
                .select("sku")
                .all()
            ],
            ["A1", "C1"],
        )
        self.assertEqual(
            [
                r["sku"]
                for r in items.where("name", "ILIKE", "bolt%")
                .select("sku")
                .all()
            ],
            ["A1", "A2"],
        )

        # New operators also work on update() and delete().
        updated = items.where("qty", "<", 10).update(qty=10)
        self.assertEqual(updated, 2)
        deleted = items.where("name", "ilike", "%bolt%").delete()
        self.assertEqual(deleted, 2)
        self.assertEqual(items.count(), 3)

    def test_where_operator_validation(self) -> None:
        self._seed_items()
        items = self.db.table("items")

        with self.assertRaises(TypeError):
            items.where("qty", "in", "10").select("*").all()
        with self.assertRaises(TypeError):
            items.where("qty", "in", [True]).select("*").all()
        with self.assertRaises(TypeError):
            items.where("qty", "not in", ["5"]).select("*").all()
        with self.assertRaises(TypeError):
            items.where("qty", "like", "5%").select("*").all()
        with self.assertRaises(TypeError):
            items.where("name", "ilike", 123).select("*").all()
        with self.assertRaises(TypeError):
            items.where("qty", ">=", True).select("*").all()
        with self.assertRaises(TypeError):
            items.where("qty", [], 5).select("*").all()  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            items.where(123, "=", 5).select("*").all()  # type: ignore[arg-type]

    def test_order_by_limit_offset_and_first(self) -> None:
        self._seed_items()
        items = self.db.table("items")

        # Sort by column not in select(): qty ascending, then sku descending.
        ordered = (
            items.order_by("qty", "asc")
            .order_by("sku", "DESC")
            .select("sku")
            .all()
        )
        self.assertEqual(
            [r["sku"] for r in ordered], ["B2", "A2", "C1", "A1", "B1"]
        )

        # Paging: offset + limit on sorted rows.
        page = (
            items.order_by("qty")
            .order_by("sku")
            .offset(1)
            .limit(2)
            .select("sku", "qty")
            .all()
        )
        self.assertEqual(
            page, [{"sku": "B2", "qty": 5}, {"sku": "C1", "qty": 15}]
        )

        # Edge cases: limit(0), offset past end, first().
        self.assertEqual(items.limit(0).select("sku").all(), [])
        self.assertEqual(items.offset(10).select("sku").all(), [])
        self.assertEqual(
            items.order_by("qty", "desc").select("sku").first(),
            {"sku": "B1"},
        )
        self.assertIsNone(
            items.where("qty", ">", 100).select("sku").first()
        )
        self.assertIsNone(items.limit(0).select("sku").first())
        self.assertEqual(
            items.order_by("qty", "desc").limit(5).select("sku").first(),
            {"sku": "B1"},
        )
        self.assertEqual(
            items.order_by("qty").order_by("sku").offset(2).select("sku").first(),
            {"sku": "C1"},
        )

        # Lazy validation on order_by / limit / offset.
        bad_dir = items.order_by("qty", "sideways").select("*")
        bad_col = items.order_by("missing").select("*")
        bad_lim = items.limit(-1).select("*")
        bad_lim_bool = items.limit(True).select("*")
        bad_off = items.offset(-2).select("*")
        for q, exc in (
            (bad_dir, ValueError),
            (bad_col, ValueError),
            (bad_lim, ValueError),
            (bad_lim_bool, TypeError),
            (bad_off, ValueError),
        ):
            with self.assertRaises(exc):
                q.all()

    def test_count_and_clause_guards(self) -> None:
        self._seed_items()
        items = self.db.table("items")

        self.assertEqual(items.count(), 5)
        self.assertEqual(items.where("qty", ">=", 15).count(), 3)
        self.assertEqual(items.where("qty", ">", 100).count(), 0)

        for bad in (
            items.select("sku"),
            items.order_by("qty"),
            items.limit(2),
            items.offset(1),
        ):
            with self.assertRaises(ValueError):
                bad.count()
            with self.assertRaises(ValueError):
                bad.explain(count=True)
            with self.assertRaises(ValueError):
                bad.insert(sku="Z1", name="z", qty=1)
            with self.assertRaises(ValueError):
                bad.insert_many([{"sku": "Z1", "name": "z", "qty": 1}])
            with self.assertRaises(ValueError):
                bad.update_all(qty=1)
            with self.assertRaises(ValueError):
                bad.delete_all()

        filtered = items.where("sku", "=", "A1")
        for bad in (
            filtered.order_by("qty"),
            filtered.limit(1),
            filtered.offset(1),
        ):
            with self.assertRaises(ValueError):
                bad.update(qty=99)
            with self.assertRaises(ValueError):
                bad.delete()

    def test_sql_formats_new_operators_and_clauses_lazily(self) -> None:
        fresh = Path(self._tmp.name) / "no_disk"
        db = BIDBMS(fresh)
        q = (
            db.table("books")
            .where("year", ">=", 1990)
            .where("author", "in", ["Murakami", "Ishiguro"])
            .where("title", "ilike", "%the%")
            .order_by("year", "asc")
            .order_by("title", "desc")
            .limit(2)
            .offset(2)
            .select("title", "author")
        )
        self.assertEqual(
            q.sql(),
            (
                "SELECT title, author FROM books "
                "WHERE year >= ? AND author IN (?, ?) AND title ILIKE ? "
                "ORDER BY year ASC NULLS LAST, title DESC NULLS LAST "
                "LIMIT 2 OFFSET 2",
                [1990, "Murakami", "Ishiguro", "%the%"],
            ),
        )
        self.assertEqual(
            db.table("books")
            .where("year", "in", [])
            .where("author", "not in", [])
            .select("*")
            .sql(),
            ("SELECT * FROM books WHERE 1 = 0 AND 1 = 1", []),
        )
        self.assertEqual(
            db.table("books")
            .where("year", ">=", 1990)
            .sql(count=True),
            ("SELECT COUNT(*) FROM books WHERE year >= ?", [1990]),
        )
        with self.assertRaisesRegex(ValueError, "Unsupported operator"):
            db.table("books").where("year", "between", (1, 2)).select("*").sql()
        with self.assertRaises(TypeError):
            db.table("books").where("year", [], 1).select("*").sql()  # type: ignore[arg-type]
        self.assertFalse(fresh.exists())

    def test_a_group_prints_its_parentheses_in_sql_and_explain(self) -> None:
        self._seed_items()
        q = (
            self.db.table("items")
            .where("qty", ">", 1)
            .where(
                any_of(
                    ("sku", "=", "A1"),
                    all_of(("qty", "<", 9), ("sku", "in", ["B", "C"])),
                )
            )
            .select("sku")
        )
        self.assertEqual(
            q.sql(),
            (
                "SELECT sku FROM items "
                "WHERE qty > ? AND (sku = ? OR (qty < ? AND sku IN (?, ?)))",
                [1, "A1", 9, "B", "C"],
            ),
        )
        self.assertIn(
            "Filter (qty > 1 AND (sku = 'A1' OR (qty < 9 AND sku IN ('B', 'C'))))",
            q.explain(),
        )

    def test_a_wrong_or_says_how_to_write_it(self) -> None:
        items = self.db.table("items")
        sku = ("sku", "=", "A1")
        one_group = "or one any_of(...) or all_of(...)"
        for write, message in (
            (lambda: items.or_where(*sku), "for OR, write .where(any_of(...))"),
            (lambda: items.where_any(sku), "for OR, write .where(any_of(...))"),
            (lambda: items.where({"or": [sku]}), one_group),
            (lambda: items.where(any_of(sku), any_of(sku)), one_group),
            (lambda: any_of(*sku), "takes (column, operator, value) tuples"),
            (lambda: any_of([sku, sku]), "takes (column, operator, value) tuples"),
            (any_of, "needs at least one condition"),
        ):
            with self.assertRaises((AttributeError, TypeError, ValueError)) as caught:
                write()
            shown = "".join(traceback.format_exception_only(caught.exception))
            self.assertIn(message, shown)
            self.assertNotIn("Did you mean", shown)

    def test_explain_shows_a_subquery_that_ran_once(self) -> None:
        self._seed_items()
        items = self.db.table("items")
        most = items.aggregate(most=fn.max("qty")).select("most")
        plan = items.where("qty", "<", most).select("sku").explain(analyze=True)
        shown = [line.split("  [")[0] for line in plan.splitlines()]
        self.assertEqual(
            shown,
            [
                "Project (columns=sku)",
                "-> Filter (qty < (subquery 1))",
                "  -> Scan (table=items, columns=sku, qty)",
                "  -> Subquery 1",
                "    -> Project (columns=most)",
                "      -> Aggregate (MAX(qty) AS most)",
                "        -> Scan (table=items, columns=qty)",
            ],
        )
        self.assertIn("Subquery 1  [rows=1, time=", plan)

    def test_a_wrong_subquery_says_how_to_fix_it(self) -> None:
        self._seed_items()
        items = self.db.table("items")
        every_qty = items.select("qty")
        most = items.aggregate(most=fn.max("qty")).select("most")
        elsewhere = BIDBMS(self.data_dir / "other").table("items").select("qty")
        for query, error, message in (
            (items.where("qty", "=", every_qty), ValueError, "or 'in' to match any"),
            (items.where("qty", "!=", every_qty), ValueError, "or 'not in' to match"),
            (items.where("qty", "in", items), ValueError, "selects one column"),
            (items.where("qty", "in", items.select("*")), ValueError, "one column"),
            (items.where("sku", "in", every_qty), TypeError, "sku is text and the"),
            (items.where("qty", "in", elsewhere), ValueError, "read the same database"),
            (items.where("qty", "not in", most), ValueError, "Add .having('most',"),
        ):
            with self.assertRaisesRegex(error, re.escape(message)):
                query.count()
        with self.assertRaisesRegex(ValueError, r"gave 5 rows; .* in the query$"):
            items.where("qty", ">", every_qty).count()

    def test_a_query_joined_as_a_table_runs_once(self) -> None:
        self._seed_items()
        items = self.db.table("items")
        by_name = items.group_by("name").aggregate(most=fn.max("qty"))
        joined = items.join(
            by_name.select("name", "most").as_table("by_name"),
            on=("items.name", "by_name.name"),
        ).where("items.qty", "=", col("by_name.most"))
        plan = joined.select("items.sku").explain(analyze=True)
        node, project, aggregate, scan = plan.splitlines()[4:]
        self.assertIn("-> Query by_name (columns=name, most)  [rows=25, loops=5", node)
        self.assertIn("buffered=5", node)
        for below in (project, aggregate, scan):
            self.assertIn("[rows=5, ", below)
            self.assertNotIn("loops", below)

    def test_a_wrong_query_as_a_table_says_how_to_fix_it(self) -> None:
        items = self.db.table("items")
        skus = items.select("sku")
        on = ("items.sku", "s.sku")
        both = items.join(skus.as_table("s"), on=on).select("items.sku", "s.sku")
        joined = items.join(items.select("sku", "qty").as_table("s"), on=on)
        for run, message in (
            (lambda: self.db.table(skus).count(), 'query.as_table("name")'),
            (lambda: items.join(skus, on=on).count(), 'query.as_table("name")'),
            (lambda: skus.as_("s"), 'write .as_table("name")'),
            (lambda: skus.as_table("Bad Name"), "Bad table name"),
            (
                lambda: self.db.table(both.as_table("b")).count(),
                "two columns named sku, from items.sku and s.sku",
            ),
            (
                lambda: self.db.table(skus.as_table("s")).delete_all(),
                "s is a query; a write needs a table",
            ),
            (
                lambda: joined.where("items.qty", "<", "s.qty").count(),
                "write col('s.qty')",
            ),
            (
                lambda: joined.where(col("items.qty"), "<", 5).count(),  # type: ignore[call-overload]
                "the column's name alone: 'items.qty'",
            ),
            (
                lambda: joined.where("items.qty", "<", col("s.sku")).count(),
                "items.qty is int and s.sku is text",
            ),
            (
                lambda: joined.where("items.qty", "<", col("s.quantity")).count(),
                "Unknown column: s.quantity (columns: s.sku, s.qty)",
            ),
        ):
            with self.assertRaises((AttributeError, TypeError, ValueError)) as caught:
                run()
            self.assertIn(message, str(caught.exception))

    def test_explain_plan_analyze_and_early_stop(self) -> None:
        self._seed_items()
        items = self.db.table("items")

        # explain(analyze=False) does not open the table CSV file.
        q_limit = items.where("qty", ">=", 15).limit(2).select("sku")
        plan_text = q_limit.explain()
        self.assertIn("Project (columns=sku)", plan_text)
        self.assertIn("-> Limit (count=2)", plan_text)
        self.assertIn("-> Filter (qty >= 15)", plan_text)
        self.assertIn("-> Scan (table=items, columns=sku, qty)", plan_text)
        self.assertNotIn("rows=", plan_text)

        # explain(analyze=True) stops Scan early at row 3 (A1=20, A2=5, B1=30).
        analyzed = q_limit.explain(analyze=True)
        self.assertIn("Limit (count=2)  [rows=2,", analyzed)
        self.assertIn("Filter (qty >= 15)  [rows=2, removed=1,", analyzed)
        self.assertIn("Scan (table=items, columns=sku, qty)  [rows=3,", analyzed)
        self.assertIn("bytes=", analyzed)

        # Adding ORDER BY forces Scan to read all 5 rows and Sort to buffer 3.
        q_sort = (
            items.where("qty", ">=", 15)
            .order_by("qty", "asc")
            .offset(1)
            .limit(1)
            .select("sku")
        )
        analyzed_sort = q_sort.explain(analyze=True)
        self.assertIn("Offset (skip=1)  [rows=1, skipped=1,", analyzed_sort)
        self.assertIn(
            "Sort (by=qty ASC NULLS LAST)  [rows=2, buffered=3,",
            analyzed_sort,
        )
        self.assertIn("Filter (qty >= 15)  [rows=3, removed=2,", analyzed_sort)
        self.assertIn("Scan (table=items, columns=sku, qty)  [rows=5,", analyzed_sort)

        # explain(count=True, analyze=True) prunes unused columns.
        analyzed_cnt = items.where("qty", ">=", 15).explain(
            count=True, analyze=True
        )
        self.assertIn("Aggregate (COUNT(*) AS count)  [rows=1,", analyzed_cnt)
        self.assertIn("Scan (table=items, columns=qty)  [rows=5,", analyzed_cnt)

        analyzed_cnt_all = items.explain(count=True, analyze=True)
        self.assertIn("Aggregate (COUNT(*) AS count)  [rows=1,", analyzed_cnt_all)
        self.assertIn(
            "Scan (table=items, columns=(none))  [rows=5,", analyzed_cnt_all
        )

    def test_executor_nodes_type_and_file_close_on_early_stop(self) -> None:
        self._seed_items()
        path = self.data_dir / "items.csv"
        columns = {
            "sku": ColumnDef(TYPES["text"]),
            "name": ColumnDef(TYPES["text"]),
            "qty": ColumnDef(TYPES["int"]),
        }
        scan = executor.Scan(path, "items", columns, ("sku", "qty"))
        plan = executor.Project(
            executor.Limit(
                executor.Filter(scan, columns, (("qty", ">=", 15),)),
                1,
            ),
            {"sku": columns["sku"]},
        )
        self.assertIsInstance(plan, executor.Project)
        rows = executor.execute_plan(plan)
        self.assertEqual(rows, [{"sku": "A1"}])
        self.assertIsNone(scan._file)
        self.assertGreater(scan.bytes_read, 0)
        # Re-opening closes any prior file handle cleanly.
        scan.open()
        first_handle = scan._file
        self.assertIsNotNone(first_handle)
        scan.open()
        assert first_handle is not None
        self.assertTrue(first_handle.closed)
        scan.close()

        # wrap_analyze works on any PlanNode subclass without type dispatch.
        class TagNode(executor.PlanNode):
            def __init__(self, child: executor.PlanNode) -> None:
                self.child = child

            def children(self) -> tuple[executor.PlanNode, ...]:
                return (self.child,)

            def set_children(
                self, children: tuple[executor.PlanNode, ...]
            ) -> None:
                (self.child,) = children

            def extra_stats(self) -> tuple[str, ...]:
                return ("tag=ok",)

            def next(self) -> executor.Row | None:
                return self.child.next()

        custom = executor.wrap_analyze(
            TagNode(executor.Scan(path, "items", columns, ("sku",)))
        )
        self.assertEqual(len(executor.execute_plan(custom)), 5)
        self.assertIn("TagNode  [rows=5, tag=ok,", executor.format_plan(custom))


class TestDataTypes(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name) / "db"
        self.db = BIDBMS(self.data_dir)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_create_table_rejects_legacy_and_python_type_names(self) -> None:
        bad_types: list[object] = [
            "varchar",
            "varchar(255)",
            "char",
            "str",
            "string",
            "bigint",
            "timestamp",
            "timestamptz",
            "numeric",
            "money",
            "INT",
            int,
            str,
            bool,
            float,
            Decimal,
            date,
            datetime,
        ]
        for bad in bad_types:
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(ValueError, "Unsupported type"):
                    self.db.create_table(
                        "t",
                        {"x": bad},  # type: ignore[dict-item]
                        primary_key="x",
                    )

    def test_int_enforces_64_bit_signed_bounds_and_rejects_bool(self) -> None:
        self.db.create_table("nums", {"n": "int"}, primary_key="n")
        nums = self.db.table("nums")
        lo = -(1 << 63)
        hi = (1 << 63) - 1
        nums.insert(n=lo)
        nums.insert(n=hi)
        nums.insert(n=10)
        nums.insert(n=9)
        self.assertEqual(
            [r["n"] for r in nums.order_by("n", "asc").select("n").all()],
            [lo, 9, 10, hi],
        )
        with self.assertRaises(TypeError):
            nums.insert(n=True)
        with self.assertRaises(ValueError):
            nums.insert(n=hi + 1)
        with self.assertRaises(ValueError):
            nums.insert(n=lo - 1)
        with self.assertRaises(ValueError):
            nums.where("n", "=", hi + 1).select("n").all()

        # Sequence start/set/next also respect signed 64-bit bounds.
        with self.assertRaises(ValueError):
            self.db.create_sequence("too_big", start=hi + 1)
        max_seq = self.db.create_sequence("at_max", start=hi)
        self.assertEqual(max_seq.next(), hi)
        with self.assertRaises(ValueError):
            max_seq.next()

    def test_text_handles_full_utf8_and_emoji_code_point_sort(self) -> None:
        self.db.create_table(
            "notes", {"id": "int", "label": "text"}, primary_key="id"
        )
        notes = self.db.table("notes")
        notes.insert_many(
            [
                {"id": 1, "label": "🏆"},
                {"id": 2, "label": "🚀"},
                {"id": 3, "label": "🤡"},
                {"id": 4, "label": "👍"},
                {"id": 5, "label": "👎"},
                {"id": 6, "label": "Knausgård"},
                {"id": 7, "label": "García Márquez"},
            ]
        )
        with self.assertRaises(TypeError):
            notes.insert(id=8, label=1984)
        top_emojis = (
            notes.where("id", "in", [1, 2, 3])
            .order_by("label", "desc")
            .select("label")
            .all()
        )
        self.assertEqual(
            [r["label"] for r in top_emojis], ["🤡", "🚀", "🏆"]
        )
        thumbs = (
            notes.where("id", "in", [4, 5])
            .order_by("label", "desc")
            .select("label")
            .all()
        )
        self.assertEqual([r["label"] for r in thumbs], ["👎", "👍"])

    def test_text_past_the_csv_modules_own_limit_reads_back(self) -> None:
        # Python's csv module refuses to read a cell over 131,072 characters.
        long = "x" * 131_073
        self.db.create_table(
            "notes", {"id": "int", "body": "text"}, primary_key="id"
        )
        notes = self.db.table("notes")
        notes.insert(id=1, body=long)
        source = Path(self._tmp.name) / "notes_to_load.csv"
        source.write_text(f"id,body\n2,{long}\n")
        notes.copy_from_csv(source)
        self.assertEqual(notes.where("body", "=", long).count(), 2)

    def test_bool_strict_validation_csv_format_and_ordering(self) -> None:
        self.db.create_table(
            "flags",
            {"name": "text", "enabled": "bool"},
            primary_key="name",
        )
        flags = self.db.table("flags")
        flags.insert(name="a", enabled=True)
        flags.insert(name="b", enabled=False)
        for bad in (0, 1, 42, "true", "yes"):
            with self.subTest(bad=bad):
                with self.assertRaises(TypeError):
                    flags.insert(name="bad", enabled=bad)
        self.assertEqual(
            (self.data_dir / "flags.csv").read_text(encoding="utf-8"),
            "name,enabled\na,true\nb,false\n",
        )
        self.assertEqual(
            flags.where("enabled", "=", True).select("name").all(),
            [{"name": "a"}],
        )
        self.assertEqual(
            [
                r["name"]
                for r in flags.order_by("enabled", "asc").select("name").all()
            ],
            ["b", "a"],
        )
        with self.assertRaises(TypeError):
            flags.where("enabled", "like", "t%").select("name").all()

    def test_float_strict_validation_rejects_nan_infinity_and_int(self) -> None:
        self.db.create_table(
            "readings",
            {"id": "int", "temp_c": "float"},
            primary_key="id",
        )
        readings = self.db.table("readings")
        row = readings.insert(id=1, temp_c=-0.0)
        self.assertEqual(row["temp_c"], 0.0)
        self.assertEqual(
            (self.data_dir / "readings.csv").read_text(encoding="utf-8"),
            "id,temp_c\n1,0.0\n",
        )
        readings.insert(id=2, temp_c=21.4)
        readings.insert(id=3, temp_c=-4.25)
        self.assertEqual(
            [
                r["temp_c"]
                for r in readings.order_by("temp_c", "asc")
                .select("temp_c")
                .all()
            ],
            [-4.25, 0.0, 21.4],
        )
        for bad_type in (21, True, "21.4", Decimal("21.4")):
            with self.subTest(bad_type=bad_type):
                with self.assertRaises(TypeError):
                    readings.insert(id=9, temp_c=bad_type)
        for bad_val in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(bad_val=bad_val):
                with self.assertRaises(ValueError):
                    readings.insert(id=9, temp_c=bad_val)

    def test_decimal_preserves_scale_enforces_16_byte_bounds_and_keys(
        self,
    ) -> None:
        self.db.create_table(
            "scores",
            {"code": "text", "val": "decimal"},
            primary_key="code",
            unique=["val"],
        )
        scores = self.db.table("scores")
        scores.insert(code="a", val=Decimal("4.50"))
        scores.insert(code="b", val=Decimal("1e-7"))
        scores.insert(code="c", val=Decimal("1E+3"))
        scores.insert(code="d", val=Decimal("-0.00"))
        scores.insert(code="e", val=Decimal("9" * 28))

        csv_text = (self.data_dir / "scores.csv").read_text(encoding="utf-8")
        self.assertEqual(
            csv_text,
            "code,val\n"
            "a,4.50\n"
            "b,0.0000001\n"
            "c,1000\n"
            "d,0.00\n"
            f"e,{'9' * 28}\n",
        )
        # Preserved scale on read, equal numerically to 4.5.
        [a_row] = (
            scores.where("val", "=", Decimal("4.5")).select("*").all()
        )
        self.assertEqual(str(a_row["val"]), "4.50")
        # Unique check catches 4.5 colliding with 4.50.
        with self.assertRaises(IntegrityError):
            scores.insert(code="dup", val=Decimal("4.5"))

        # Strict type rejections (float, int, str, bool).
        for bad_type in (4.75, 4, "4.75", True):
            with self.subTest(bad_type=bad_type):
                with self.assertRaises(TypeError):
                    scores.insert(code="bad", val=bad_type)
        # Range and non-finite rejections.
        for bad_val in (
            Decimal("NaN"),
            Decimal("Infinity"),
            Decimal("-Infinity"),
            Decimal("1E+100"),
            Decimal("1E-29"),
            Decimal("9" * 29),
        ):
            with self.subTest(bad_val=bad_val):
                with self.assertRaises(ValueError):
                    scores.insert(code="bad", val=bad_val)

    def test_date_rejects_datetime_and_empty_string(self) -> None:
        self.db.create_table(
            "events",
            {"name": "text", "happened_on": "date"},
            primary_key="name",
        )
        events = self.db.table("events")
        events.insert(name="b", happened_on=date(2026, 11, 24))
        events.insert(name="a", happened_on=date(2024, 1, 5))
        self.assertEqual(
            [
                r["name"]
                for r in events.order_by("happened_on", "asc")
                .select("name")
                .all()
            ],
            ["a", "b"],
        )
        with self.assertRaises(TypeError):
            events.insert(
                name="dt",
                happened_on=datetime(2026, 11, 24, 0, 0, tzinfo=UTC),
            )
        with self.assertRaises(TypeError):
            events.insert(name="empty", happened_on="")
        # Tampered CSV with empty cell (NULL) or "" fails loudly on read.
        (self.data_dir / "events.csv").write_text(
            "name,happened_on\nbad,\n", encoding="utf-8"
        )
        with self.assertRaisesRegex(ValueError, "happened_on: NULL in non-nullable"):
            events.select("*").all()
        (self.data_dir / "events.csv").write_text(
            'name,happened_on\nbad,""\n', encoding="utf-8"
        )
        with self.assertRaisesRegex(ValueError, "Invalid date: ''"):
            events.select("*").all()

    def test_instant_normalizes_utc_rejects_naive_and_checks_keys(
        self,
    ) -> None:
        self.db.create_table(
            "logs",
            {"id": "int", "at": "instant"},
            primary_key="id",
            unique=["at"],
        )
        logs = self.db.table("logs")
        chicago = timezone(timedelta(hours=-6))
        tokyo = timezone(timedelta(hours=9))
        row = logs.insert(
            id=1, at=datetime(2026, 12, 17, 10, 0, tzinfo=chicago)
        )
        self.assertEqual(
            row["at"], datetime(2026, 12, 17, 16, 0, tzinfo=UTC)
        )
        self.assertEqual(
            (self.data_dir / "logs.csv").read_text(encoding="utf-8"),
            "id,at\n1,2026-12-17T16:00:00Z\n",
        )
        # Same instant written in another timezone collides on UNIQUE.
        with self.assertRaises(IntegrityError):
            logs.insert(
                id=2, at=datetime(2026, 12, 18, 1, 0, tzinfo=tokyo)
            )
        # Filtering works across timezones.
        matched = (
            logs.where(
                "at", "=", datetime(2026, 12, 18, 1, 0, tzinfo=tokyo)
            )
            .select("id")
            .all()
        )
        self.assertEqual(matched, [{"id": 1}])
        # Naive datetime is rejected on insert and filter.
        with self.assertRaises(ValueError):
            logs.insert(id=3, at=datetime(2026, 12, 17, 10, 0))
        with self.assertRaises(ValueError):
            logs.where("at", "=", datetime(2026, 12, 17, 10, 0)).select(
                "id"
            ).all()
        with self.assertRaises(TypeError):
            logs.insert(id=4, at=date(2026, 12, 17))

    def test_static_defaults_round_trip_for_all_seven_types(self) -> None:
        chicago = timezone(timedelta(hours=-6))
        self.db.create_table(
            "typed_defaults",
            {
                "id": "int",
                "label": Column("text", default="ok"),
                "active": Column("bool", default=False),
                "temp": Column("float", default=21.5),
                "rating": Column("decimal", default=Decimal("4.50")),
                "day": Column("date", default=date(2026, 11, 24)),
                "created_at": Column(
                    "instant",
                    default=datetime(2026, 12, 17, 10, 0, tzinfo=chicago),
                ),
            },
            primary_key="id",
        )
        # Reload via a fresh BIDBMS instance to test _structure.csv parsing.
        reloaded = BIDBMS(self.data_dir).table("typed_defaults")
        row = reloaded.insert(id=1)
        self.assertEqual(
            row,
            {
                "id": 1,
                "label": "ok",
                "active": False,
                "temp": 21.5,
                "rating": Decimal("4.50"),
                "day": date(2026, 11, 24),
                "created_at": datetime(
                    2026, 12, 17, 16, 0, tzinfo=UTC
                ),
            },
        )
        self.assertEqual(str(row["rating"]), "4.50")

    def test_column_nullability_defaults_and_schema_refusals(self) -> None:
        # defaults= keyword is retired in favor of Column(..., default=...).
        with self.assertRaises(TypeError):
            self.db.create_table(
                "old_api",
                {"id": "int", "note": "text"},
                primary_key="id",
                defaults={"note": ""},  # type: ignore[call-arg]
            )
        # Primary key column cannot be nullable (single or composite).
        with self.assertRaisesRegex(
            ValueError, "Primary key column cannot be nullable"
        ):
            self.db.create_table(
                "bad_pk",
                {"id": Column("int", nullable=True)},
                primary_key="id",
            )
        with self.assertRaisesRegex(
            ValueError, "Primary key column cannot be nullable"
        ):
            self.db.create_table(
                "bad_comp_pk",
                {"a": "int", "b": Column("text", nullable=True)},
                primary_key=("a", "b"),
            )
        # Non-nullable column cannot default to NULL (ValueError, not IntegrityError).
        with self.assertRaisesRegex(
            ValueError, "Non-nullable column cannot default to NULL"
        ):
            self.db.create_table(
                "bad_def",
                {"id": "int", "title": Column("text", default=None)},
                primary_key="id",
            )
        # nullable must be an actual bool.
        with self.assertRaises(TypeError):
            self.db.create_table(
                "bad_bool",
                {"id": "int", "note": Column("text", nullable=1)},  # type: ignore[arg-type]
                primary_key="id",
            )

        # Nullable is not optional: without default=None the column must be given.
        self.db.create_table(
            "loans",
            {
                "id": "int",
                "lent_at": Column("date", nullable=True),
                "returned_at": Column("date", nullable=True, default=None),
                "note_null": Column("text", nullable=True, default=None),
                "note_empty": Column("text", nullable=True, default=""),
                "note_word": Column("text", nullable=True, default="null"),
                "note_req": Column("text", nullable=True),
            },
            primary_key="id",
        )
        structure_text = (self.data_dir / "_structure.csv").read_text()
        self.assertIn("loans,lent_at,date,true,\n", structure_text)
        self.assertIn("loans,returned_at,date,true,null\n", structure_text)
        self.assertIn("loans,note_null,text,true,null\n", structure_text)
        self.assertIn("loans,note_empty,text,true,''\n", structure_text)
        self.assertIn("loans,note_word,text,true,'null'\n", structure_text)
        self.assertIn("loans,note_req,text,true,\n", structure_text)

        # Reload from _structure.csv through a fresh BIDBMS instance.
        loans = BIDBMS(self.data_dir).table("loans")
        with self.assertRaisesRegex(
            ValueError, r"Missing columns: \['lent_at', 'note_req'\]"
        ):
            loans.insert(id=1)

        row = loans.insert(id=1, lent_at=None, note_req=None)
        self.assertEqual(
            row,
            {
                "id": 1,
                "lent_at": None,
                "returned_at": None,
                "note_null": None,
                "note_empty": "",
                "note_word": "null",
                "note_req": None,
            },
        )
        self.assertEqual(loans.select("*").all(), [row])

    def test_not_null_constraint_raises_integrity_error(self) -> None:
        ids = self.db.create_sequence("book_ids")
        self.db.create_table(
            "records",
            {
                "id": Column("int", default=ids),
                "title": "text",
                "lent_at": Column("date", nullable=True, default=None),
            },
            primary_key="id",
            unique=["title"],
        )
        records = self.db.table("records")
        records.insert(title="First")
        with self.assertRaisesRegex(
            IntegrityError, "NOT NULL constraint failed: title"
        ):
            records.insert(title=None)
        self.assertEqual(ids.current(), 1)
        with self.assertRaisesRegex(
            IntegrityError, "NOT NULL constraint failed: title"
        ):
            records.insert_many([{"title": "Good"}, {"title": None}])
        self.assertEqual(ids.current(), 1)
        with self.assertRaisesRegex(
            IntegrityError, "NOT NULL constraint failed: title"
        ):
            records.where("id", "=", 1).update(title=None)
        with self.assertRaisesRegex(
            IntegrityError, "NOT NULL constraint failed: title"
        ):
            records.update_all(title=None)
        # Corrupted CSV with an empty cell in a non-nullable column fails on read.
        (self.data_dir / "records.csv").write_text(
            "id,title,lent_at\n1,,\n", encoding="utf-8"
        )
        with self.assertRaisesRegex(ValueError, "title: NULL in non-nullable"):
            records.select("*").all()

    def test_csv_minimal_quoting_awkward_values_and_truncated_rows(self) -> None:
        self.db.create_table(
            "notes",
            {"id": "int", "body": Column("text", nullable=True)},
            primary_key="id",
        )
        notes = self.db.table("notes")
        awkward: list[str | None] = [
            None,
            "",
            "null",
            "'null'",
            "''",
            "hello",
            "a,b",
            'a"b',
            '"',
            "a\nb",
            "a\rb",
            "a\r\nb",
            " leading",
            "trailing ",
        ]
        for idx, val in enumerate(awkward, start=1):
            notes.insert(id=idx, body=val)
        raw_csv = (self.data_dir / "notes.csv").read_text(encoding="utf-8")
        # NULL -> unquoted empty cell; "" -> quoted ""; normal text unquoted.
        self.assertIn("1,\n", raw_csv)
        self.assertIn('2,""\n', raw_csv)
        self.assertIn("3,null\n", raw_csv)
        self.assertIn("6,hello\n", raw_csv)

        reloaded = BIDBMS(self.data_dir).table("notes").select("*").all()
        self.assertEqual([r["body"] for r in reloaded], awkward)

        # A truncated row must raise ValueError, never silently become NULL.
        (self.data_dir / "notes.csv").write_text(
            "id,body\n1,ok\n2\n", encoding="utf-8"
        )
        with self.assertRaisesRegex(ValueError, "expected 2 columns, got 1"):
            notes.select("*").all()
        with self.assertRaisesRegex(ValueError, "expected 2 columns, got 1"):
            notes.where("id", "=", 1).update(body="new")

        # An extra column must also raise ValueError.
        (self.data_dir / "notes.csv").write_text(
            "id,body\n1,ok,extra\n", encoding="utf-8"
        )
        with self.assertRaisesRegex(ValueError, "expected 2 columns, got 3"):
            notes.select("*").all()

    def test_three_valued_logic_operators_and_sql(self) -> None:
        self.db.create_table(
            "books",
            {
                "id": "int",
                "title": "text",
                "note": Column("text", nullable=True, default=None),
                "lent_at": Column("date", nullable=True, default=None),
            },
            primary_key="id",
        )
        books = self.db.table("books")
        d24 = date(2026, 11, 24)
        d28 = date(2026, 11, 28)
        books.insert(id=1, title="My Struggle", note="lent", lent_at=d24)
        books.insert(id=2, title="Kafka", note="", lent_at=d28)
        books.insert(id=3, title="Lonesome Dove", note=None, lent_at=None)

        def titles(q) -> list[str]:
            return [r["title"] for r in q.select("title").all()]

        # Comparisons against a NULL cell yield NULL (dropped by WHERE).
        self.assertEqual(titles(books.where("lent_at", "=", d24)), ["My Struggle"])
        self.assertEqual(titles(books.where("lent_at", "!=", d24)), ["Kafka"])
        self.assertEqual(titles(books.where("lent_at", "<", d28)), ["My Struggle"])
        self.assertEqual(
            titles(books.where("lent_at", "<=", d28)), ["My Struggle", "Kafka"]
        )
        self.assertEqual(titles(books.where("lent_at", ">", d24)), ["Kafka"])
        self.assertEqual(
            titles(books.where("lent_at", ">=", d24)), ["My Struggle", "Kafka"]
        )
        self.assertEqual(
            titles(books.where("lent_at", "in", [d24])), ["My Struggle"]
        )
        self.assertEqual(
            titles(books.where("lent_at", "not in", [d24])), ["Kafka"]
        )
        self.assertEqual(
            titles(books.where("note", "like", "%")), ["My Struggle", "Kafka"]
        )
        self.assertEqual(
            titles(books.where("note", "ilike", "%")), ["My Struggle", "Kafka"]
        )

        # Empty IN drops all; empty NOT IN makes no comparison so NULL stays.
        self.assertEqual(titles(books.where("lent_at", "in", [])), [])
        self.assertEqual(
            titles(books.where("lent_at", "not in", [])),
            ["My Struggle", "Kafka", "Lonesome Dove"],
        )

        # IS NULL / IS NOT NULL (legal on nullable and non-nullable columns).
        self.assertEqual(titles(books.where("lent_at", "is", None)), ["Lonesome Dove"])
        self.assertEqual(
            titles(books.where("lent_at", "IS NOT", None)),
            ["My Struggle", "Kafka"],
        )
        self.assertEqual(titles(books.where("title", "is", None)), [])
        self.assertEqual(
            titles(books.where("title", "is not", None)),
            ["My Struggle", "Kafka", "Lonesome Dove"],
        )

        # IS [NOT] DISTINCT FROM works uniformly for values and None.
        self.assertEqual(
            titles(books.where("lent_at", "is distinct from", d24)),
            ["Kafka", "Lonesome Dove"],
        )
        self.assertEqual(
            titles(books.where("lent_at", "is not distinct from", d24)),
            ["My Struggle"],
        )
        self.assertEqual(
            titles(books.where("lent_at", "is distinct from", None)),
            ["My Struggle", "Kafka"],
        )
        self.assertEqual(
            titles(books.where("lent_at", "is not distinct from", None)),
            ["Lonesome Dove"],
        )
        self.assertEqual(
            titles(books.where("title", "is distinct from", None)),
            ["My Struggle", "Kafka", "Lonesome Dove"],
        )
        self.assertEqual(
            titles(books.where("title", "is not distinct from", None)),
            [],
        )

        # Distinct empty string "" vs NULL.
        self.assertEqual(titles(books.where("note", "=", "")), ["Kafka"])
        self.assertEqual(titles(books.where("note", "is", None)), ["Lonesome Dove"])

        # Invalid None shapes are refused at BOTH execution and .sql().
        fresh = BIDBMS(Path(self._tmp.name) / "lazy_sql")
        for column, op, val in [
            ("lent_at", "=", None),
            ("lent_at", "!=", None),
            ("lent_at", "<", None),
            ("lent_at", "<=", None),
            ("lent_at", ">", None),
            ("lent_at", ">=", None),
            ("note", "like", None),
            ("note", "ilike", None),
            ("lent_at", "in", [d24, None]),
            ("lent_at", "not in", [d24, None]),
            ("lent_at", "is", d24),
            ("lent_at", "is not", ""),
        ]:
            with self.subTest(column=column, op=op, val=val):
                with self.assertRaises(ValueError):
                    books.where(column, op, val).select("title").all()
                with self.assertRaises(ValueError):
                    fresh.table("books").where(column, op, val).select("title").sql()

        # .sql() formatting for IS NULL / IS NOT NULL and IS [NOT] DISTINCT FROM.
        self.assertEqual(
            fresh.table("books")
            .where("lent_at", "is", None)
            .where("note", "is not", None)
            .select("title")
            .sql(),
            (
                "SELECT title FROM books WHERE lent_at IS NULL AND note IS NOT NULL",
                [],
            ),
        )
        self.assertEqual(
            fresh.table("books")
            .where("lent_at", "is distinct from", d24)
            .where("note", "is not distinct from", None)
            .select("title")
            .sql(),
            (
                "SELECT title FROM books "
                "WHERE lent_at IS DISTINCT FROM ? AND note IS NOT DISTINCT FROM ?",
                [d24, None],
            ),
        )

        # update() and delete() honor 3VL (!= skips NULL, is distinct from includes it).
        self.assertEqual(
            books.where("lent_at", "!=", d24).update(note="updated"), 1
        )
        self.assertIsNone(
            books.where("id", "=", 3).select("note").first()["note"]  # type: ignore[index]
        )
        self.assertEqual(
            books.where("lent_at", "is distinct from", d24).update(
                note="distinct"
            ),
            2,
        )
        self.assertEqual(
            books.where("id", "=", 3).select("note").first()["note"],  # type: ignore[index]
            "distinct",
        )

    def test_order_by_nulls_last_default_override_and_stability(self) -> None:
        self.db.create_table(
            "books",
            {
                "id": "int",
                "title": "text",
                "lent_at": Column("date", nullable=True, default=None),
            },
            primary_key="id",
        )
        books = self.db.table("books")
        books.insert(id=1, title="Zebra", lent_at=None)
        books.insert(id=2, title="Middle", lent_at=date(2026, 11, 24))
        books.insert(id=3, title="Alpha", lent_at=None)
        books.insert(id=4, title="Latest", lent_at=date(2026, 11, 28))

        def titles(q) -> list[str]:
            return [r["title"] for r in q.select("title").all()]

        # NULLS LAST in both ASC and DESC by default.
        self.assertEqual(
            titles(books.order_by("lent_at", "asc").order_by("title", "asc")),
            ["Middle", "Latest", "Alpha", "Zebra"],
        )
        self.assertEqual(
            titles(books.order_by("lent_at", "desc").order_by("title", "asc")),
            ["Latest", "Middle", "Alpha", "Zebra"],
        )
        # Override to NULLS FIRST (preserving secondary sort stability!).
        self.assertEqual(
            titles(
                books.order_by("lent_at", "desc", nulls="first").order_by(
                    "title", "asc"
                )
            ),
            ["Alpha", "Zebra", "Latest", "Middle"],
        )
        self.assertEqual(
            titles(
                books.order_by("lent_at", "asc", nulls="first").order_by(
                    "title", "desc"
                )
            ),
            ["Zebra", "Alpha", "Middle", "Latest"],
        )
        self.assertEqual(
            books.order_by("lent_at", "desc", nulls="first")
            .select("title")
            .sql(),
            ("SELECT title FROM books ORDER BY lent_at DESC NULLS FIRST", []),
        )
        with self.assertRaises(ValueError):
            books.order_by("lent_at", "asc", nulls="middle").select("title").sql()
        with self.assertRaises(TypeError):
            books.order_by("lent_at", "asc", nulls=1).select("title").sql()  # type: ignore[arg-type]

    def test_unique_allows_multiple_nulls_and_nullable_sequence(self) -> None:
        nums = self.db.create_sequence("badge_nums")
        self.db.create_table(
            "members",
            {
                "id": "int",
                "email": Column("text", nullable=True, default=None),
                "org": "text",
                "code": Column("text", nullable=True, default=None),
                "badge": Column("int", nullable=True, default=nums),
            },
            primary_key="id",
            unique=["email", ("org", "code")],
        )
        members = self.db.table("members")
        # Multiple NULLs in single and composite unique keys are allowed.
        r1 = members.insert(id=1, org="acme")
        r2 = members.insert(id=2, org="acme")
        self.assertEqual(r1["badge"], 1)
        self.assertEqual(r2["badge"], 2)
        # Batch insert allows multiple NULLs; badge=None skips sequence.
        self.assertEqual(
            members.insert_many(
                [
                    {"id": 3, "org": "acme", "email": None, "badge": None},
                    {"id": 4, "org": "acme", "email": None},
                ]
            ),
            2,
        )
        self.assertEqual(
            members.where("id", "=", 3).select("badge").first()["badge"],  # type: ignore[index]
            None,
        )
        self.assertEqual(
            members.where("id", "=", 4).select("badge").first()["badge"],  # type: ignore[index]
            3,
        )
        # Non-null duplicates still raise IntegrityError on insert and update.
        members.insert(id=5, org="acme", email="a@x.com", code="C1")
        with self.assertRaisesRegex(IntegrityError, "Duplicate unique key"):
            members.insert(id=6, org="beta", email="a@x.com")
        with self.assertRaisesRegex(IntegrityError, "Duplicate unique key"):
            members.insert(id=6, org="acme", code="C1")
        with self.assertRaisesRegex(IntegrityError, "Duplicate unique key"):
            members.where("id", "=", 1).update(email="a@x.com")
        # Updating multiple rows' unique column back to None succeeds.
        self.assertEqual(
            members.where("id", "in", [1, 5]).update(email=None), 2
        )

    def test_copy_from_csv_loads_nulls_empty_text_defaults_and_rejects_bad(
        self,
    ) -> None:
        ids = self.db.create_sequence("copy_ids")
        self.db.create_table(
            "loans",
            {
                "id": Column("int", default=ids),
                "title": "text",
                "note": Column("text", nullable=True, default=None),
                "lent_at": Column("date", nullable=True, default=None),
            },
            primary_key="id",
            unique=["title"],
        )
        loans = self.db.table("loans")
        src = Path(self._tmp.name) / "import.csv"
        src.write_text(
            'title,note,lent_at\n'
            'Lonesome Dove,,\n'
            'Kafka on the Shore,"",2026-11-28\n'
            'Catch-22,borrowed,2026-11-20\n',
            encoding="utf-8",
        )
        self.assertEqual(loans.copy_from_csv(src), 3)
        self.assertEqual(
            loans.select("*").all(),
            [
                {
                    "id": 1,
                    "title": "Lonesome Dove",
                    "note": None,
                    "lent_at": None,
                },
                {
                    "id": 2,
                    "title": "Kafka on the Shore",
                    "note": "",
                    "lent_at": date(2026, 11, 28),
                },
                {
                    "id": 3,
                    "title": "Catch-22",
                    "note": "borrowed",
                    "lent_at": date(2026, 11, 20),
                },
            ],
        )

        # Header-only CSV returns 0 without advancing sequence.
        empty_csv = Path(self._tmp.name) / "empty.csv"
        empty_csv.write_text("title,note\n", encoding="utf-8")
        self.assertEqual(loans.copy_from_csv(empty_csv), 0)
        self.assertEqual(ids.current(), 3)

        # NULL in non-nullable column raises IntegrityError without writing.
        bad_null = Path(self._tmp.name) / "bad_null.csv"
        bad_null.write_text("title,lent_at\n,2026-11-24\n", encoding="utf-8")
        with self.assertRaisesRegex(
            IntegrityError, r"bad_null\.csv line 2: NOT NULL constraint failed: title"
        ):
            loans.copy_from_csv(bad_null)
        self.assertEqual(loans.count(), 3)

        # The title before it is two lines, so the bad row is on line 4.
        bad_date = Path(self._tmp.name) / "bad_date.csv"
        bad_date.write_text(
            'title,lent_at\n"Two\nlines",2026-11-24\nKafka,24/11/2026\n',
            encoding="utf-8",
        )
        with self.assertRaisesRegex(
            ValueError, r"bad_date\.csv line 4: lent_at: Invalid date: '24/11/2026'"
        ):
            loans.copy_from_csv(bad_date)

        # Truncated row, unknown column, duplicate header, and clauses rejected.
        short_row = Path(self._tmp.name) / "short.csv"
        short_row.write_text("title,lent_at\nOnlyOne\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "expected 2 columns, got 1"):
            loans.copy_from_csv(short_row)

        unknown_col = Path(self._tmp.name) / "unknown.csv"
        unknown_col.write_text("title,bogus\nA,1\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Unknown column: bogus"):
            loans.copy_from_csv(unknown_col)

        dup_col = Path(self._tmp.name) / "dup.csv"
        dup_col.write_text("title,title\nA,B\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Duplicate column"):
            loans.copy_from_csv(dup_col)

        with self.assertRaises(ValueError):
            loans.where("id", "=", 1).copy_from_csv(empty_csv)
        with self.assertRaises(ValueError):
            self.db.table("_structure").copy_from_csv(empty_csv)
        with self.assertRaises(TypeError):
            loans.copy_from_csv(123)  # type: ignore[arg-type]


class TestForeignKeys(unittest.TestCase):
    """loans.book_id and loans.friend_id each point at another table's id."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name) / "db"
        self.db = BIDBMS(self.data_dir)
        self.db.create_table(
            "friends", {"id": "int", "name": "text"}, primary_key="id"
        )
        self.db.create_table(
            "books", {"id": "int", "title": "text"}, primary_key="id"
        )
        self.db.create_table(
            "loans",
            {
                "id": "int",
                "book_id": "int",
                "friend_id": Column("int", nullable=True),
            },
            primary_key="id",
            foreign_keys={
                "book_id": ("books", "id"),
                "friend_id": ("friends", "id"),
            },
        )
        self.friends = self.db.table("friends")
        self.books = self.db.table("books")
        self.loans = self.db.table("loans")
        self.friends.insert_many(
            [
                {"id": 1, "name": "Paul Beatty"},
                {"id": 2, "name": "Kazuo Ishiguro"},
                {"id": 3, "name": "Haruki Murakami"},
            ]
        )
        self.books.insert_many(
            [
                {"id": 1, "title": "Lonesome Dove"},
                {"id": 9, "title": "Catch-22"},
                {"id": 12, "title": "The Unconsoled"},
            ]
        )
        self.loans.insert_many(
            [
                {"id": 1, "book_id": 1, "friend_id": 2},
                {"id": 2, "book_id": 9, "friend_id": 1},
            ]
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def rows(self, table: str) -> list[dict]:
        return self.db.table(table).select("*").order_by("id").all()

    def assert_refused(self, text: str, write, table: str) -> None:
        """The write raises a foreign key error and leaves the table as it was."""
        before = (self.data_dir / f"{table}.csv").read_text()
        with self.assertRaisesRegex(IntegrityError, text):
            write()
        self.assertEqual((self.data_dir / f"{table}.csv").read_text(), before)

    def test_a_foreign_key_is_a_row_in_the_keys_catalog(self) -> None:
        loans = [
            line
            for line in (self.data_dir / "_keys.csv").read_text().splitlines()
            if line.startswith("loans,")
        ]
        self.assertEqual(
            loans,
            [
                "loans,1,primary,1,id,,",
                "loans,2,foreign,1,book_id,books,id",
                "loans,3,foreign,1,friend_id,friends,id",
            ],
        )

    def test_a_foreign_key_follows_the_unique_keys_in_the_catalog(self) -> None:
        self.db.create_table(
            "notes",
            {"id": "int", "book_id": "int", "page": "int"},
            primary_key="id",
            unique=[("book_id", "page")],
            foreign_keys={"book_id": ("books", "id")},
        )
        notes = [
            line
            for line in (self.data_dir / "_keys.csv").read_text().splitlines()
            if line.startswith("notes,")
        ]
        self.assertEqual(
            notes,
            [
                "notes,1,primary,1,id,,",
                "notes,2,unique,1,book_id,,",
                "notes,2,unique,2,page,,",
                "notes,3,foreign,1,book_id,books,id",
            ],
        )

    def test_foreign_keys_are_read_back_from_disk(self) -> None:
        again = BIDBMS(self.data_dir)
        with self.assertRaisesRegex(IntegrityError, "Foreign key"):
            again.table("loans").insert(id=3, book_id=99, friend_id=1)
        with self.assertRaisesRegex(IntegrityError, "Foreign key"):
            again.table("friends").where("id", "=", 1).delete()

    def test_insert_needs_a_row_for_each_foreign_key(self) -> None:
        row = self.loans.insert(id=3, book_id=12, friend_id=3)
        self.assertEqual(row, {"id": 3, "book_id": 12, "friend_id": 3})
        self.assert_refused(
            r"loans\.book_id=99 has no row in books",
            lambda: self.loans.insert(id=4, book_id=99, friend_id=1),
            "loans",
        )
        self.assert_refused(
            r"loans\.friend_id=99 has no row in friends",
            lambda: self.loans.insert(id=4, book_id=12, friend_id=99),
            "loans",
        )

    def test_a_null_foreign_key_is_not_checked(self) -> None:
        self.loans.insert(id=3, book_id=12, friend_id=None)
        self.assertIsNone(self.rows("loans")[-1]["friend_id"])
        one = self.loans.where("id", "=", 1)
        self.assertEqual(one.update(friend_id=None), 1)

    def test_insert_many_with_one_missing_row_inserts_nothing(self) -> None:
        self.assert_refused(
            r"loans\.book_id=99 has no row in books",
            lambda: self.loans.insert_many(
                [
                    {"id": 3, "book_id": 12, "friend_id": 3},
                    {"id": 4, "book_id": 99, "friend_id": 3},
                ]
            ),
            "loans",
        )

    def test_a_refused_insert_does_not_advance_its_sequence(self) -> None:
        self.db.create_sequence("notes_id_seq")
        self.db.create_table(
            "notes",
            {
                "id": Column("int", default=self.db.sequence("notes_id_seq")),
                "book_id": "int",
                "page": "int",
            },
            primary_key="id",
            unique=[("book_id", "page")],
            foreign_keys={"book_id": ("books", "id")},
        )
        notes = self.db.table("notes")
        with self.assertRaisesRegex(IntegrityError, "Foreign key"):
            notes.insert(book_id=99, page=1)
        self.assertEqual(notes.insert(book_id=9, page=1)["id"], 1)

    def test_a_repeated_key_is_reported_before_a_broken_foreign_key(self) -> None:
        # PostgreSQL also checks foreign keys last, once every row is written.
        with self.assertRaisesRegex(IntegrityError, "Duplicate primary key"):
            self.loans.insert(id=1, book_id=99, friend_id=1)
        with self.assertRaisesRegex(IntegrityError, "Duplicate primary key"):
            self.loans.update_all(id=7, book_id=99)

    def test_update_needs_a_row_for_the_new_foreign_key(self) -> None:
        self.assertEqual(self.loans.where("id", "=", 1).update(friend_id=3), 1)
        self.assert_refused(
            r"loans\.friend_id=99 has no row in friends",
            lambda: self.loans.where("id", "=", 1).update(friend_id=99),
            "loans",
        )
        self.assert_refused(
            r"loans\.book_id=99 has no row in books",
            lambda: self.loans.update_all(book_id=99),
            "loans",
        )

    def test_an_update_that_matches_no_row_checks_nothing(self) -> None:
        self.assertEqual(self.loans.where("id", "=", 50).update(friend_id=99), 0)

    def test_delete_is_refused_while_a_foreign_key_points_at_the_row(self) -> None:
        self.assert_refused(
            r"loans\.friend_id=1 still points at a row in friends",
            lambda: self.friends.where("id", "=", 1).delete(),
            "friends",
        )
        self.assert_refused(
            r"loans\.book_id=1 still points at a row in books",
            self.books.delete_all,
            "books",
        )
        self.assertEqual(self.friends.where("id", "=", 3).delete(), 1)
        self.assertEqual(self.books.where("id", "=", 12).delete(), 1)

    def test_delete_the_rows_that_point_at_it_then_the_row(self) -> None:
        self.assertEqual(self.loans.where("friend_id", "=", 1).delete(), 1)
        self.assertEqual(self.friends.where("id", "=", 1).delete(), 1)
        self.assertEqual([r["id"] for r in self.rows("friends")], [2, 3])

    def test_a_primary_key_cannot_change_while_a_foreign_key_points_at_it(
        self,
    ) -> None:
        self.assert_refused(
            r"loans\.friend_id=2 still points at a row in friends",
            lambda: self.friends.where("id", "=", 2).update(id=20),
            "friends",
        )
        self.assertEqual(self.friends.where("id", "=", 3).update(id=30), 1)
        # the key is written and not changed, so no row loses what points at it
        self.assertEqual(self.friends.where("id", "=", 2).update(id=2), 1)
        self.assertEqual(
            self.friends.where("id", "=", 2).update(name="K. Ishiguro"), 1
        )

    def test_create_table_refuses_a_foreign_key_it_cannot_check(self) -> None:
        columns = {"id": "int", "book_id": "int", "title": "text"}
        not_a_pair = r"must be a \(table, column\) tuple"
        wrong: list[tuple[type[Exception], str, object]] = [
            (ValueError, "Unknown column in foreign_keys: nope",
             {"nope": ("books", "id")}),
            (ValueError, "Unknown table in foreign_keys: shelves",
             {"book_id": ("shelves", "id")}),
            # a table cannot point at itself: it is not there yet
            (ValueError, "Unknown table in foreign_keys: notes",
             {"book_id": ("notes", "id")}),
            (ValueError, "Unknown table in foreign_keys: _sequences",
             {"title": ("_sequences", "name")}),
            (ValueError, "title is not the primary key of books",
             {"title": ("books", "title")}),
            (ValueError, "title is text and books.id is int",
             {"title": ("books", "id")}),
            (TypeError, not_a_pair, {"book_id": "books"}),
            (TypeError, not_a_pair, {"book_id": ["books", "id"]}),
            (TypeError, "foreign_keys must map a column",
             [("book_id", "books", "id")]),
        ]
        for error, text, foreign_keys in wrong:
            with self.subTest(foreign_keys=foreign_keys):
                with self.assertRaisesRegex(error, text):
                    self.db.create_table(
                        "notes",
                        columns,
                        primary_key="id",
                        foreign_keys=foreign_keys,  # type: ignore[arg-type]
                    )
                self.assertFalse((self.data_dir / "notes.csv").exists())

    def test_a_foreign_key_must_point_at_a_whole_primary_key(self) -> None:
        self.db.create_table(
            "seats",
            {"show": "text", "seat": "int"},
            primary_key=("show", "seat"),
        )
        with self.assertRaisesRegex(ValueError, "seat is not the primary key"):
            self.db.create_table(
                "tickets",
                {"id": "int", "seat": "int"},
                primary_key="id",
                foreign_keys={"seat": ("seats", "seat")},
            )


class TestJoins(unittest.TestCase):
    """friends, books, and the loans that point at both."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name) / "db"
        self.db = BIDBMS(self.data_dir)
        self.db.create_table(
            "friends", {"id": "int", "name": "text"}, primary_key="id"
        )
        self.db.create_table(
            "books", {"id": "int", "title": "text"}, primary_key="id"
        )
        self.db.create_table(
            "loans",
            {
                "id": "int",
                "book_id": "int",
                "friend_id": "int",
                "lent_at": "date",
                "returned_at": Column("date", nullable=True),
            },
            primary_key="id",
            foreign_keys={
                "book_id": ("books", "id"),
                "friend_id": ("friends", "id"),
            },
        )
        self.db.table("friends").insert_many(
            [
                {"id": 1, "name": "Paul Beatty"},
                {"id": 2, "name": "Kazuo Ishiguro"},
                {"id": 3, "name": "Haruki Murakami"},
            ]
        )
        self.db.table("books").insert_many(
            [
                {"id": 1, "title": "Lonesome Dove"},
                {"id": 3, "title": "My Struggle: Book 1"},
                {"id": 6, "title": "Kafka on the Shore"},
                {"id": 9, "title": "Catch-22"},
                {"id": 12, "title": "The Unconsoled"},
            ]
        )
        day = date.fromisoformat
        self.db.table("loans").insert_many(
            [
                {"id": 1, "book_id": 1, "friend_id": 2,
                 "lent_at": day("2026-10-02"), "returned_at": day("2026-10-20")},
                {"id": 2, "book_id": 9, "friend_id": 1,
                 "lent_at": day("2026-11-20"), "returned_at": None},
                {"id": 3, "book_id": 3, "friend_id": 2,
                 "lent_at": day("2026-11-24"), "returned_at": None},
                {"id": 4, "book_id": 6, "friend_id": 1,
                 "lent_at": day("2026-11-28"), "returned_at": None},
            ]
        )
        self.loans_and_books = self.db.table("loans").join(
            "books", on=("loans.book_id", "books.id")
        )
        self.friends_and_loans = self.db.table("friends").left_join(
            "loans", on=("friends.id", "loans.friend_id")
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_a_join_returns_each_pair_of_matching_rows(self) -> None:
        rows = (
            self.loans_and_books.order_by("loans.id")
            .select("loans.id", "books.title")
            .all()
        )
        self.assertEqual(
            rows,
            [
                {"loans.id": 1, "books.title": "Lonesome Dove"},
                {"loans.id": 2, "books.title": "Catch-22"},
                {"loans.id": 3, "books.title": "My Struggle: Book 1"},
                {"loans.id": 4, "books.title": "Kafka on the Shore"},
            ],
        )

    def test_on_names_its_two_columns_in_either_order(self) -> None:
        flipped = self.db.table("loans").join(
            "books", on=("books.id", "loans.book_id")
        )
        select = ("loans.id", "books.title")
        self.assertEqual(
            flipped.order_by("loans.id").select(*select).all(),
            self.loans_and_books.order_by("loans.id").select(*select).all(),
        )

    def test_select_star_is_every_column_of_every_table_in_join_order(
        self,
    ) -> None:
        row = self.loans_and_books.where("loans.id", "=", 2).select("*").first()
        self.assertEqual(
            row,
            {
                "loans.id": 2,
                "loans.book_id": 9,
                "loans.friend_id": 1,
                "loans.lent_at": date(2026, 11, 20),
                "loans.returned_at": None,
                "books.id": 9,
                "books.title": "Catch-22",
            },
        )
        self.assertEqual(list(row), [
            "loans.id", "loans.book_id", "loans.friend_id", "loans.lent_at",
            "loans.returned_at", "books.id", "books.title",
        ])

    def test_an_inner_join_drops_a_row_with_no_match(self) -> None:
        names = (
            self.db.table("friends")
            .join("loans", on=("friends.id", "loans.friend_id"))
            .select("friends.name")
            .all()
        )
        self.assertNotIn({"friends.name": "Haruki Murakami"}, names)
        self.assertEqual(len(names), 4)

    def test_a_left_join_keeps_a_row_with_no_match_once_with_nulls(
        self,
    ) -> None:
        rows = (
            self.friends_and_loans.order_by("friends.id")
            .order_by("loans.id")
            .select("friends.name", "loans.id", "loans.lent_at")
            .all()
        )
        self.assertEqual(
            [(r["friends.name"], r["loans.id"]) for r in rows],
            [
                ("Paul Beatty", 2),
                ("Paul Beatty", 4),
                ("Kazuo Ishiguro", 1),
                ("Kazuo Ishiguro", 3),
                ("Haruki Murakami", None),
            ],
        )
        self.assertIsNone(rows[-1]["loans.lent_at"])

    def test_a_left_joined_column_is_nullable_in_the_joined_row(self) -> None:
        # loans.id is NOT NULL in its table and NULL for Haruki Murakami here
        no_loan = self.friends_and_loans.where("loans.id", "is", None)
        self.assertEqual(
            no_loan.select("friends.name").all(),
            [{"friends.name": "Haruki Murakami"}],
        )
        # a comparison with that NULL is NULL, so WHERE drops the row
        not_two = self.friends_and_loans.where("loans.id", "!=", 2)
        self.assertEqual(not_two.count(), 3)
        distinct = self.friends_and_loans.where("loans.id", "is distinct from", 2)
        self.assertEqual(distinct.count(), 4)
        # NULLs sort last, and first when asked
        first = self.friends_and_loans.order_by("loans.id", nulls="first")
        self.assertEqual(
            first.select("friends.name").first(),
            {"friends.name": "Haruki Murakami"},
        )

    def test_a_null_in_a_join_column_equals_nothing(self) -> None:
        for name in ("shelves", "boxes"):
            self.db.create_table(
                name,
                {"id": "int", "code": Column("text", nullable=True)},
                primary_key="id",
            )
            self.db.table(name).insert_many(
                [{"id": 1, "code": "a"}, {"id": 2, "code": None}]
            )
        on = ("shelves.code", "boxes.code")
        select = ("shelves.id", "boxes.id")
        inner = self.db.table("shelves").join("boxes", on=on)
        self.assertEqual(
            inner.select(*select).all(), [{"shelves.id": 1, "boxes.id": 1}]
        )
        left = self.db.table("shelves").left_join("boxes", on=on)
        self.assertEqual(
            left.order_by("shelves.id").select(*select).all(),
            [
                {"shelves.id": 1, "boxes.id": 1},
                {"shelves.id": 2, "boxes.id": None},
            ],
        )

    def test_three_tables_join_in_the_order_given(self) -> None:
        out = (
            self.loans_and_books.join(
                "friends", on=("loans.friend_id", "friends.id")
            )
            .where("loans.returned_at", "is", None)
            .order_by("loans.lent_at")
            .select("books.title", "friends.name")
        )
        self.assertEqual(
            out.all(),
            [
                {"books.title": "Catch-22", "friends.name": "Paul Beatty"},
                {
                    "books.title": "My Struggle: Book 1",
                    "friends.name": "Kazuo Ishiguro",
                },
                {
                    "books.title": "Kafka on the Shore",
                    "friends.name": "Paul Beatty",
                },
            ],
        )

    def test_an_inner_join_after_a_left_join_drops_the_null_rows(self) -> None:
        # The Unconsoled has no loan, so its loans.friend_id is NULL and equals nothing.
        books = (
            self.db.table("books")
            .left_join("loans", on=("books.id", "loans.book_id"))
            .join("friends", on=("loans.friend_id", "friends.id"))
            .select("books.title")
            .all()
        )
        self.assertEqual(len(books), 4)
        self.assertNotIn({"books.title": "The Unconsoled"}, books)

    def test_a_join_sorts_pages_and_counts(self) -> None:
        paged = (
            self.loans_and_books.order_by("books.title", "desc")
            .limit(2)
            .offset(1)
            .select("books.title")
        )
        self.assertEqual(
            paged.all(),
            [
                {"books.title": "Lonesome Dove"},
                {"books.title": "Kafka on the Shore"},
            ],
        )
        self.assertEqual(self.loans_and_books.count(), 4)
        self.assertEqual(self.friends_and_loans.count(), 5)
        returned = self.loans_and_books.where("loans.returned_at", "is not", None)
        self.assertEqual(returned.count(), 1)

    def test_sql_prints_the_joins(self) -> None:
        query = (
            self.loans_and_books.left_join(
                "friends", on=("friends.id", "loans.friend_id")
            )
            .where("friends.name", "=", "Paul Beatty")
            .select("books.title")
        )
        self.assertEqual(
            query.sql(),
            (
                "SELECT books.title FROM loans "
                "JOIN books ON loans.book_id = books.id "
                "LEFT JOIN friends ON friends.id = loans.friend_id "
                "WHERE friends.name = ?",
                ["Paul Beatty"],
            ),
        )
        self.assertEqual(
            self.loans_and_books.sql(count=True),
            (
                "SELECT COUNT(*) FROM loans "
                "JOIN books ON loans.book_id = books.id",
                [],
            ),
        )

    def test_explain_shows_a_nested_loop_reading_the_inner_table_again(
        self,
    ) -> None:
        query = self.loans_and_books.select("books.title")
        self.assertEqual(
            query.explain(),
            "Project (columns=books.title)\n"
            "-> Nested Loop Join (loans.book_id = books.id)\n"
            "  -> Scan (table=loans, columns=book_id)\n"
            "  -> Scan (table=books, columns=id, title)",
        )
        analyzed = query.explain(analyze=True)
        # 4 loans, and all 5 books read once for each of them
        self.assertIn("Scan (table=loans, columns=book_id)  [rows=4, bytes=", analyzed)
        self.assertIn(
            "Scan (table=books, columns=id, title)  [rows=20, loops=4, bytes=",
            analyzed,
        )
        books_bytes = (self.data_dir / "books.csv").stat().st_size
        self.assertIn(f"loops=4, bytes={4 * books_bytes:,},", analyzed)
        left = self.friends_and_loans.select("friends.name").explain()
        self.assertIn(
            "Nested Loop Left Join (friends.id = loans.friend_id)", left
        )

    def test_building_a_join_touches_no_files(self) -> None:
        fresh = BIDBMS(Path(self._tmp.name) / "fresh")
        pending = fresh.table("loans").join("nope", on=("loans.x", "nope.y"))
        self.assertEqual(
            repr(pending.select("*")),
            "Query(_table='loans', _joins=(('inner', 'nope', "
            "('loans.x', 'nope.y')),), _filters=(), _select=('*',), "
            "_order_by=(), _limit=None, _offset=None, "
            "_group_by=(), _aggregates=(), _having=())",
        )
        self.assertFalse((Path(self._tmp.name) / "fresh").exists())

    def test_a_join_it_cannot_run_is_refused(self) -> None:
        loans = self.db.table("loans")
        on = ("loans.book_id", "books.id")
        wrong: list[tuple[type[Exception], str, object]] = [
            (ValueError, "Unknown table: shelves",
             loans.join("shelves", on=("loans.book_id", "shelves.id"))),
            # a table is in a query once, so it cannot join itself
            (ValueError, "Table is already in the query: loans",
             loans.join("loans", on=("loans.id", "loans.book_id"))),
            (ValueError, "Table is already in the query: books",
             loans.join("books", on=on).join("books", on=on)),
            (TypeError, "on must be a pair of table.column names",
             loans.join("books", on="loans.book_id")),  # type: ignore[arg-type]
            (TypeError, "on must be a pair of table.column names",
             loans.join("books", on=["loans.book_id", "books.id"])),  # type: ignore[arg-type]
            (TypeError, "A table is a name or query.as_table",
             loans.join(7, on=on)),  # type: ignore[arg-type]
            (ValueError, "on must compare a column of books with a column",
             loans.join("books", on=("loans.book_id", "loans.id"))),
            (ValueError, "on must compare a column of books with a column",
             loans.join("books", on=("friends.id", "books.id"))),
            (ValueError, "on must compare a column of books with a column",
             loans.join("books", on=("book_id", "id"))),
            (ValueError, "Unknown column: books.nope",
             loans.join("books", on=("loans.book_id", "books.nope"))),
            (ValueError, "Unknown column: loans.nope",
             loans.join("books", on=("loans.nope", "books.id"))),
            (TypeError, "loans.book_id is int and books.title is text",
             loans.join("books", on=("loans.book_id", "books.title"))),
        ]
        for error, text, query in wrong:
            with self.subTest(text=text):
                with self.assertRaisesRegex(error, text):
                    query.select("*").all()  # type: ignore[attr-defined]
                with self.assertRaisesRegex(error, text):
                    query.count()  # type: ignore[attr-defined]

    def test_in_a_join_every_column_is_named_with_its_table(self) -> None:
        joined = self.loans_and_books
        hint = "in a join, name each column as table.column"
        with self.assertRaisesRegex(ValueError, f"Unknown column: title; {hint}"):
            joined.select("title").all()
        with self.assertRaisesRegex(ValueError, f"Unknown column: id; {hint}"):
            joined.where("id", "=", 1).select("*").all()
        with self.assertRaisesRegex(ValueError, f"Unknown column: id; {hint}"):
            joined.where("id", "=", 1).count()
        with self.assertRaisesRegex(ValueError, f"Unknown column: lent_at; {hint}"):
            joined.order_by("lent_at").select("*").all()
        with self.assertRaisesRegex(ValueError, "books.nope \\(columns: books.id, "):
            joined.select("books.nope").all()
        with self.assertRaisesRegex(ValueError, "Unknown column: friends.name"):
            joined.select("friends.name").all()

    def test_a_write_cannot_follow_a_join(self) -> None:
        joined = self.loans_and_books
        writes = {
            "insert": lambda: joined.insert(id=9),
            "insert_many": lambda: joined.insert_many([{"id": 9}]),
            "copy_from_csv": lambda: joined.copy_from_csv("nope.csv"),
            "update": lambda: joined.where("loans.id", "=", 1).update(book_id=3),
            "update_all": lambda: joined.update_all(book_id=3),
            "delete": lambda: joined.where("loans.id", "=", 1).delete(),
            "delete_all": joined.delete_all,
        }
        for method, write in writes.items():
            with self.subTest(method=method):
                text = f"{method}\\(\\) cannot be used with \\.join"
                with self.assertRaisesRegex(ValueError, text):
                    write()
        self.assertEqual(self.db.table("loans").count(), 4)

    def test_a_full_join_keeps_unmatched_rows_from_both_sides(self) -> None:
        self.db.create_table(
            "catalog",
            {"id": "int", "isbn": "text", "title": "text"},
            primary_key="id",
        )
        self.db.create_table(
            "shelf_scan",
            {"id": "int", "isbn": "text", "shelf": "text"},
            primary_key="id",
        )
        self.db.table("catalog").insert_many(
            [
                {"id": 1, "isbn": "978-0-1", "title": "Lonesome Dove"},
                {"id": 2, "isbn": "978-0-2", "title": "Catch-22"},
                {"id": 3, "isbn": "978-0-3", "title": "The Unconsoled"},
            ]
        )
        self.db.table("shelf_scan").insert_many(
            [
                {"id": 1, "isbn": "978-0-1", "shelf": "A1"},
                {"id": 2, "isbn": "978-0-3", "shelf": "B2"},
                {"id": 3, "isbn": "978-0-9", "shelf": "C4"},
            ]
        )
        reconcile = self.db.table("catalog").full_join(
            "shelf_scan", on=("catalog.isbn", "shelf_scan.isbn")
        )
        rows = (
            reconcile.order_by("catalog.id")
            .order_by("shelf_scan.id")
            .select("catalog.title", "shelf_scan.isbn", "shelf_scan.shelf")
            .all()
        )
        self.assertEqual(
            rows,
            [
                {
                    "catalog.title": "Lonesome Dove",
                    "shelf_scan.isbn": "978-0-1",
                    "shelf_scan.shelf": "A1",
                },
                {
                    "catalog.title": "Catch-22",
                    "shelf_scan.isbn": None,
                    "shelf_scan.shelf": None,
                },
                {
                    "catalog.title": "The Unconsoled",
                    "shelf_scan.isbn": "978-0-3",
                    "shelf_scan.shelf": "B2",
                },
                {
                    "catalog.title": None,
                    "shelf_scan.isbn": "978-0-9",
                    "shelf_scan.shelf": "C4",
                },
            ],
        )
        # Outer columns become nullable in a full join, so IS NULL finds right-only rows
        uncataloged = reconcile.where("catalog.id", "is", None).select(
            "shelf_scan.isbn", "shelf_scan.shelf"
        )
        self.assertEqual(
            uncataloged.all(),
            [{"shelf_scan.isbn": "978-0-9", "shelf_scan.shelf": "C4"}],
        )
        self.assertEqual(
            reconcile.select("catalog.title", "shelf_scan.shelf").sql(),
            (
                "SELECT catalog.title, shelf_scan.shelf FROM catalog "
                "FULL OUTER JOIN shelf_scan ON catalog.isbn = shelf_scan.isbn",
                [],
            ),
        )
        plan = reconcile.select("catalog.title", "shelf_scan.shelf").explain(
            analyze=True
        )
        self.assertIn(
            "Nested Loop Full Join (catalog.isbn = shelf_scan.isbn)", plan
        )
        # 3 catalog rows + 1 final pass over shelf_scan = 4 loops
        self.assertIn("loops=4", plan)

    def test_a_full_join_with_null_keys_and_empty_tables(self) -> None:
        for name in ("shelves", "boxes"):
            self.db.create_table(
                name,
                {"id": "int", "code": Column("text", nullable=True)},
                primary_key="id",
            )
        self.db.table("shelves").insert_many(
            [{"id": 1, "code": "a"}, {"id": 2, "code": None}]
        )
        self.db.table("boxes").insert_many(
            [{"id": 1, "code": "a"}, {"id": 2, "code": None}]
        )
        full = (
            self.db.table("shelves")
            .full_join("boxes", on=("shelves.code", "boxes.code"))
            .order_by("shelves.id")
            .order_by("boxes.id")
            .select("shelves.id", "boxes.id")
        )
        # NULL never matches NULL, so both NULL rows stay separate
        self.assertEqual(
            full.all(),
            [
                {"shelves.id": 1, "boxes.id": 1},
                {"shelves.id": 2, "boxes.id": None},
                {"shelves.id": None, "boxes.id": 2},
            ],
        )

        self.db.table("shelves").delete_all()
        self.assertEqual(
            full.all(),
            [
                {"shelves.id": None, "boxes.id": 1},
                {"shelves.id": None, "boxes.id": 2},
            ],
        )


class TestGroupBy(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = BIDBMS(Path(self._tmp.name) / "data")
        self.db.create_table(
            "authors",
            {"id": "int", "name": "text"},
            primary_key="id",
            unique=["name"],
        )
        self.db.create_table(
            "books",
            {"id": "int", "title": "text", "author_id": "int", "pages": "int"},
            primary_key="id",
            foreign_keys={"author_id": ("authors", "id")},
        )
        self.db.create_table(
            "copies",
            {"id": "int", "book_id": "int", "hardcover": "bool"},
            primary_key="id",
            foreign_keys={"book_id": ("books", "id")},
        )
        self.db.create_table(
            "reads",
            {
                "id": "int",
                "book_id": "int",
                "status": "text",
                "finished_at": Column("date", nullable=True),
                "pages_read": "int",
            },
            primary_key="id",
            foreign_keys={"book_id": ("books", "id")},
        )
        self.db.create_table(
            "reviews",
            {
                "id": "int",
                "book_id": "int",
                "rating": Column("decimal", nullable=True),
            },
            primary_key="id",
            foreign_keys={"book_id": ("books", "id")},
        )
        self.db.table("authors").insert_many(
            [
                {"id": 1, "name": "McMurtry"},
                {"id": 2, "name": "Murakami"},
                {"id": 3, "name": "Heller"},
            ]
        )
        self.db.table("books").insert_many(
            [
                {"id": 1, "title": "Lonesome Dove", "author_id": 1, "pages": 840},
                {"id": 2, "title": "Last Picture Show", "author_id": 1, "pages": 280},
                {"id": 3, "title": "Wind-Up Bird", "author_id": 2, "pages": 600},
                {"id": 4, "title": "Kafka", "author_id": 2, "pages": 460},
                {"id": 5, "title": "Catch-22", "author_id": 3, "pages": 450},
            ]
        )
        self.db.table("copies").insert_many(
            [
                {"id": 1, "book_id": 1, "hardcover": True},
                {"id": 2, "book_id": 1, "hardcover": False},
                {"id": 3, "book_id": 2, "hardcover": False},
                {"id": 4, "book_id": 3, "hardcover": True},
                {"id": 5, "book_id": 4, "hardcover": False},
                {"id": 6, "book_id": 5, "hardcover": False},
            ]
        )
        self.db.table("reads").insert_many(
            [
                {"id": 1, "book_id": 1, "status": "finished",
                 "finished_at": date(2023, 6, 24), "pages_read": 840},
                {"id": 2, "book_id": 1, "status": "finished",
                 "finished_at": date(2025, 8, 2), "pages_read": 840},
                {"id": 3, "book_id": 3, "status": "dnf",
                 "finished_at": None, "pages_read": 210},
                {"id": 4, "book_id": 4, "status": "dnf",
                 "finished_at": None, "pages_read": 150},
            ]
        )
        self.db.table("reviews").insert_many(
            [
                {"id": 1, "book_id": 1, "rating": Decimal("5.00")},
                {"id": 2, "book_id": 3, "rating": None},
                {"id": 3, "book_id": 4, "rating": Decimal("4.60")},
            ]
        )
        self.books = self.db.table("books")
        self.shelf_by_author = (
            self.db.table("authors")
            .join("books", on=("authors.id", "books.author_id"))
            .join("copies", on=("books.id", "copies.book_id"))
            .group_by("authors.id", "authors.name")
            .aggregate(
                distinct_books=fn.count_distinct("books.id"),
                total_copies=fn.count("copies.id"),
            )
            .having("distinct_books", ">=", 2)
            .order_by("total_copies", "desc")
            .order_by("authors.name")
            .select("authors.name", "distinct_books", "total_copies")
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_group_by_alone_returns_each_different_key_once(self) -> None:
        keys = self.books.group_by("author_id").order_by("author_id").select("*")
        self.assertEqual(
            keys.all(), [{"author_id": 1}, {"author_id": 2}, {"author_id": 3}]
        )

    def test_aggregates_skip_null_except_count_star(self) -> None:
        totals = (
            self.db.table("reviews")
            .aggregate(
                total=fn.count(),
                rated=fn.count("rating"),
                sum_r=fn.sum("rating"),
                avg_r=fn.avg("rating"),
                min_r=fn.min("rating"),
                max_r=fn.max("rating"),
            )
            .select("*")
        )
        self.assertEqual(
            totals.all(),
            [
                {
                    "total": 3,
                    "rated": 2,
                    "sum_r": Decimal("9.60"),
                    "avg_r": Decimal("4.80"),
                    "min_r": Decimal("4.60"),
                    "max_r": Decimal("5.00"),
                }
            ],
        )

    def test_without_group_by_no_rows_still_answer_one_row(self) -> None:
        none_read = (
            self.books.where("pages", ">", 9999)
            .aggregate(n=fn.count(), total=fn.sum("pages"))
            .select("*")
        )
        self.assertEqual(none_read.all(), [{"n": 0, "total": None}])

    def test_with_group_by_no_rows_answer_no_rows(self) -> None:
        none_read = (
            self.books.where("pages", ">", 9999)
            .group_by("author_id")
            .aggregate(n=fn.count())
            .select("*")
        )
        self.assertEqual(none_read.all(), [])

    def test_null_keys_share_one_group(self) -> None:
        by_finish = (
            self.db.table("reads")
            .group_by("finished_at")
            .aggregate(n=fn.count())
            .order_by("finished_at")
            .select("*")
        )
        self.assertEqual(
            by_finish.all(),
            [
                {"finished_at": date(2023, 6, 24), "n": 1},
                {"finished_at": date(2025, 8, 2), "n": 1},
                {"finished_at": None, "n": 2},
            ],
        )

    def test_sum_and_avg_of_an_int_column_are_decimal(self) -> None:
        pages = (
            self.books.group_by("author_id")
            .aggregate(total=fn.sum("pages"), mean=fn.avg("pages"))
            .order_by("author_id")
            .select("*")
            .all()
        )
        self.assertEqual(
            pages,
            [
                {"author_id": 1, "total": Decimal(1120), "mean": Decimal(560)},
                {"author_id": 2, "total": Decimal(1060), "mean": Decimal(530)},
                {"author_id": 3, "total": Decimal(450), "mean": Decimal(450)},
            ],
        )
        for row in pages:
            self.assertIs(type(row["total"]), Decimal)
            self.assertIs(type(row["mean"]), Decimal)

    def test_avg_rounds_as_postgresql_rounds_numeric_division(self) -> None:
        self.db.create_table(
            "scores",
            {"id": "int", "stars": "int", "score": "decimal", "weight": "float"},
            primary_key="id",
        )
        self.db.table("scores").insert_many(
            [
                {"id": n, "stars": stars, "score": Decimal(f"{stars}.00"),
                 "weight": float(stars)}
                for n, stars in ((1, 1), (2, 2), (3, 2))
            ]
        )
        [mean] = (
            self.db.table("scores")
            .aggregate(
                stars=fn.avg("stars"),
                score=fn.avg("score"),
                weight=fn.avg("weight"),
            )
            .select("*")
            .all()
        )
        self.assertEqual(str(mean["stars"]), "1.6666666666666667")
        self.assertEqual(str(mean["score"]), "1.6666666666666667")
        self.assertEqual(mean["weight"], 5 / 3)

    def test_sum_and_avg_ignore_the_programs_decimal_precision(self) -> None:
        self.db.create_table(
            "payments", {"id": "int", "amount": "decimal"}, primary_key="id"
        )
        payments = self.db.table("payments")
        payments.insert_many(
            [
                {"id": 1, "amount": Decimal("12345.67")},
                {"id": 2, "amount": Decimal("0.01")},
            ]
        )
        with localcontext() as program:
            program.prec = 4
            [row] = (
                payments.aggregate(total=fn.sum("amount"), mean=fn.avg("amount"))
                .select("*")
                .all()
            )
        self.assertEqual(row["total"], Decimal("12345.68"))
        self.assertEqual(row["mean"], Decimal("6172.84"))

    def test_a_float_sum_past_the_largest_float_is_refused(self) -> None:
        self.db.create_table(
            "readings", {"id": "int", "value": "float"}, primary_key="id"
        )
        readings = self.db.table("readings")
        readings.insert_many([{"id": 1, "value": 1.7e308}, {"id": 2, "value": 1.7e308}])
        for total in (fn.sum("value"), fn.avg("value")):
            with self.subTest(total=total):
                with self.assertRaisesRegex(ValueError, "out of range"):
                    readings.aggregate(answer=total).select("answer").all()

    def test_divide_numeric_matches_postgresql(self) -> None:
        # each answer is PostgreSQL 18's, for SELECT dividend / divisor
        for dividend, divisor, answer in (
            ("5.00", 3, "1.6666666666666667"),
            ("0", 2, "0.00000000000000000000"),
            ("2", 3, "0.66666666666666666667"),
            ("123456789", 7, "17636684.142857142857"),
            ("-5", 3, "-1.6666666666666667"),
            ("99999.99", 3, "33333.330000000000"),
            ("0.0003", 7, "0.000042857142857142857143"),
        ):
            with self.subTest(dividend=dividend, divisor=divisor):
                got = divide_numeric(Decimal(dividend), Decimal(divisor))
                self.assertEqual(format(got, "f"), answer)

    def test_where_filters_rows_before_groups_and_having_filters_groups(
        self,
    ) -> None:
        long_books = (
            self.books.where("pages", ">=", 450)
            .group_by("author_id")
            .aggregate(n=fn.count())
            .having("n", ">=", 2)
            .select("*")
        )
        self.assertEqual(long_books.all(), [{"author_id": 2, "n": 2}])
        plan = long_books.explain(analyze=True)
        having = plan.index("Filter (n >= 2)  [rows=1, removed=2,")
        grouping = plan.index("HashAggregate (by=author_id; COUNT(*) AS n)")
        where = plan.index("Filter (pages >= 450)  [rows=4, removed=1,")
        self.assertLess(having, grouping)
        self.assertLess(grouping, where)

    def test_count_distinct_counts_books_where_count_counts_joined_copies(
        self,
    ) -> None:
        self.assertEqual(
            self.shelf_by_author.all(),
            [
                {"authors.name": "McMurtry", "distinct_books": 2, "total_copies": 3},
                {"authors.name": "Murakami", "distinct_books": 2, "total_copies": 2},
            ],
        )

    def test_a_left_join_counts_an_unmatched_row_but_not_its_nulls(self) -> None:
        unread = (
            self.books.left_join("reads", on=("books.id", "reads.book_id"))
            .where("books.id", "=", 2)
            .group_by("books.id", "books.title")
            .aggregate(
                row_count=fn.count(),
                attempts=fn.count("reads.id"),
                finishes=fn.count("reads.finished_at"),
            )
            .select("books.title", "row_count", "attempts", "finishes")
        )
        self.assertEqual(
            unread.all(),
            [
                {
                    "books.title": "Last Picture Show",
                    "row_count": 1,
                    "attempts": 0,
                    "finishes": 0,
                }
            ],
        )

    def test_sql_prints_aggregates_group_by_and_having(self) -> None:
        self.assertEqual(
            self.shelf_by_author.sql(),
            (
                "SELECT authors.name, COUNT(DISTINCT books.id) AS distinct_books, "
                "COUNT(copies.id) AS total_copies FROM authors "
                "JOIN books ON authors.id = books.author_id "
                "JOIN copies ON books.id = copies.book_id "
                "GROUP BY authors.id, authors.name "
                "HAVING COUNT(DISTINCT books.id) >= ? "
                "ORDER BY total_copies DESC NULLS LAST, authors.name ASC NULLS LAST",
                [2],
            ),
        )
        self.assertEqual(
            self.books.group_by("author_id")
            .aggregate(n=fn.count())
            .select("*")
            .sql(),
            ("SELECT author_id, COUNT(*) AS n FROM books GROUP BY author_id", []),
        )

    def test_explain_names_hash_aggregate_and_plain_aggregate(self) -> None:
        grouped = self.books.group_by("author_id").aggregate(n=fn.count())
        self.assertIn(
            "HashAggregate (by=author_id; COUNT(*) AS n)  [rows=3, groups=3,",
            grouped.select("*").explain(analyze=True),
        )
        whole = self.books.aggregate(n=fn.count(), total=fn.sum("pages"))
        self.assertEqual(
            whole.select("*").explain(),
            "Project (columns=n, total)\n"
            "-> Aggregate (COUNT(*) AS n, SUM(pages) AS total)\n"
            "  -> Scan (table=books, columns=pages)",
        )

    def test_count_runs_as_an_aggregate_of_count_star(self) -> None:
        self.assertEqual(self.books.where("pages", ">", 450).count(), 3)
        self.assertEqual(
            self.books.explain(count=True),
            "Aggregate (COUNT(*) AS count)\n-> Scan (table=books, columns=(none))",
        )

    def test_a_column_outside_the_group_key_is_refused_where_it_is_named(
        self,
    ) -> None:
        grouped = self.books.group_by("author_id").aggregate(n=fn.count())
        message = "Column 'title' must appear in group_by\\(\\) or be used in aggregate"
        for bad in (
            grouped.select("author_id", "title"),
            grouped.having("title", "=", "Kafka").select("*"),
            grouped.order_by("title").select("*"),
        ):
            with self.assertRaisesRegex(ValueError, message):
                bad.all()

    def test_having_needs_group_by_or_aggregate(self) -> None:
        ungrouped = self.books.having("pages", ">", 100).select("title")
        message = "having\\(\\) requires group_by\\(\\) or aggregate\\(\\)"
        with self.assertRaisesRegex(ValueError, message):
            ungrouped.all()
        with self.assertRaisesRegex(ValueError, message):
            ungrouped.sql()

    def test_group_by_and_aggregate_refuse_bad_shapes(self) -> None:
        books = self.books
        for make, error, message in (
            (books.group_by, ValueError, "requires at least one column"),
            (
                lambda: books.group_by("author_id").group_by("pages"),
                ValueError,
                "can only be called once",
            ),
            (
                lambda: books.group_by("author_id", "author_id"),
                ValueError,
                "Duplicate column in group_by\\(\\): author_id",
            ),
            (books.aggregate, ValueError, "requires at least one aggregate"),
            (
                lambda: books.aggregate(n=("total", "pages")),
                TypeError,
                r"such as fn.sum\(\"pages\"\), not \('total', 'pages'\)",
            ),
            (
                lambda: books.aggregate(n=fn.sum("*")),
                ValueError,
                r"fn.sum\(\) needs a column's name, not '\*'",
            ),
            (
                lambda: books.aggregate(n=fn.max(["pages"])),
                TypeError,
                r"fn.max\(\) takes a column's name, not",
            ),
            (
                lambda: books.aggregate(n=fn.count()).aggregate(n=fn.max("id")),
                ValueError,
                "Duplicate aggregate name: n",
            ),
        ):
            with self.subTest(message=message):
                with self.assertRaisesRegex(error, message):
                    make()

    def test_an_aggregate_refuses_a_column_it_cannot_read(self) -> None:
        for table, total, error, message in (
            ("books", fn.sum("title"), TypeError, "title is text"),
            ("books", fn.avg("title"), TypeError, "title is text"),
            ("copies", fn.min("hardcover"), TypeError, "bool column: hardcover"),
            ("books", fn.max("nope"), ValueError, "nope \\(columns: id, title"),
        ):
            query = self.db.table(table).aggregate(bad=total).select("*")
            with self.subTest(total=total):
                with self.assertRaisesRegex(error, message):
                    query.all()

    def test_an_aggregate_name_cannot_repeat_a_group_by_column(self) -> None:
        clash = (
            self.books.group_by("author_id")
            .aggregate(author_id=fn.count())
            .select("*")
        )
        with self.assertRaisesRegex(ValueError, "collides with group_by\\(\\) column"):
            clash.all()

    def test_writes_and_count_refuse_grouping(self) -> None:
        for bad in (
            self.books.group_by("author_id"),
            self.books.aggregate(n=fn.count()),
            self.books.group_by("author_id").having("author_id", "=", 1),
        ):
            with self.assertRaisesRegex(ValueError, "cannot be used with"):
                bad.count()
            with self.assertRaisesRegex(ValueError, "cannot be used with"):
                bad.delete_all()


if __name__ == "__main__":
    unittest.main()
