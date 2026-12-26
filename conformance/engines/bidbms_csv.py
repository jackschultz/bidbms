"""bidbms on CSV files, and the one file in the suite that imports bidbms.

A feature is built when the API for it is there, so no list is kept here."""

from __future__ import annotations

import importlib
import inspect
import shutil
import subprocess
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import bidbms

from ..shapes import (
    SET_OPERATORS,
    Col,
    Count,
    Delete,
    Filter,
    Group,
    Insert,
    InsertMany,
    Number,
    Outcome,
    Read,
    Rows,
    Table,
    Tables,
    Update,
    Value,
)
from . import Engine

STEP_METHODS = {
    "insert": "insert",
    "insert_many": "insert_many",
    "update": "update",
    "delete": "delete",
    "read": "all",
    "count": "count",
    "order_by": "order_by",
    "limit": "limit",
    "join": "join",
    "join.left": "left_join",
    "join.full": "full_join",
    "group_by": "group_by",
    "aggregate": "aggregate",
    "having": "having",
}
OPERATOR_FEATURES = {
    "=": "where",
    "in": "where.in",
    "like": "where.like",
    "contains": "where.contains",
    "is distinct from": "where.distinct",
}


def _operators() -> set[str]:
    found: set[str] = set()
    for module in ("conditions", "executor"):  # the executor held them at first
        try:
            holder = importlib.import_module(f"bidbms.{module}")
        except ImportError:
            continue
        for name in ("OPERATORS", "SET_OPERATORS", "NULL_OPERATORS"):
            found.update(getattr(holder, name, ()))
        found.update(getattr(holder, "DISTINCT_OPERATORS", ()))
    return found


class Bidbms(Engine):
    name = "bidbms"

    def __init__(self) -> None:
        self.folder: str | None = None
        self.db: Any = None

    def version(self) -> str:
        root = Path(bidbms.__file__).resolve().parent
        try:
            found = subprocess.run(
                ["git", "-C", str(root), "rev-parse", "--short", "HEAD"],
                capture_output=True,
                text=True,
                check=True,
            )
        except (OSError, subprocess.CalledProcessError):
            return "unknown"
        return found.stdout.strip()

    def features(self) -> frozenset[str]:
        query = getattr(bidbms, "Query", None)
        if query is None:
            return frozenset()
        have = {f for f, method in STEP_METHODS.items() if hasattr(query, method)}
        operators = _operators()
        have.update(f for op, f in OPERATOR_FEATURES.items() if op in operators)
        if hasattr(bidbms.engine, "Column") and "is" in operators:
            have.add("null")
        if "nulls" in inspect.signature(query.order_by).parameters:
            have.add("order_by.nulls")
        if "foreign_keys" in inspect.signature(bidbms.BIDBMS.create_table).parameters:
            have.add("foreign_key")
        if hasattr(bidbms, "any_of"):
            have.add("where.any_of")
        if hasattr(bidbms.engine, "Subquery"):
            have.add("where.subquery")
        if hasattr(bidbms, "col"):
            have.add("where.col")
        if hasattr(query, "as_table"):
            have.add("read.from_query")
        have.update(f"type.{name}" for name in getattr(bidbms, "TYPES", ()))
        return frozenset(have)

    def start(self, tables: Sequence[Table]) -> None:
        self.close()
        self.folder = tempfile.mkdtemp(prefix="bidbms-conformance-")
        self.db = bidbms.BIDBMS(Path(self.folder) / "data")
        for table in tables:
            columns = {
                c.name: bidbms.engine.Column(c.type, nullable=True)
                if c.nullable
                else c.type
                for c in table.columns
            }
            more: dict[str, Any] = {}
            if table.foreign_keys:
                more["foreign_keys"] = {c: (t, k) for c, t, k in table.foreign_keys}
            self.db.create_table(
                table.name,
                columns,
                primary_key=table.primary_key,
                unique=list(table.unique) or None,
                **more,
            )

    def load(self, table: Table, rows: Sequence[Sequence[Value]]) -> None:
        if rows:
            names = table.names
            self.db.table(table.name).insert_many(
                [dict(zip(names, r, strict=True)) for r in rows]
            )

    def close(self) -> None:
        if self.folder is not None:
            shutil.rmtree(self.folder, ignore_errors=True)
            self.folder = None

    def refusal(self, exc: Exception) -> str | None:
        if isinstance(exc, bidbms.IntegrityError):
            text = str(exc)
            if text.startswith("Duplicate"):
                return "duplicate_key"
            if "foreign key" in text.lower():
                return "foreign_key"
            return "null_not_allowed" if "NULL" in text else "integrity"
        if isinstance(exc, TypeError):
            return "wrong_type"
        if "'not in' a query" in str(exc):
            return "null_in_not_in"
        return "bad_request" if isinstance(exc, ValueError) else None

    def _arguments(self, item: Filter) -> tuple[Any, ...]:
        """What where() or having() takes for this filter."""
        if isinstance(item, Group):
            members = (self._arguments(each) for each in item.filters)
            group = getattr(bidbms, item.kind)
            return (group(*(m[0] if len(m) == 1 else m for m in members)),)
        column, op, value = item
        if isinstance(value, Read):
            return (column, op, self._read(value))
        if isinstance(value, Col):
            return (column, op, bidbms.col(value.name))
        return (column, op, list(value) if op in SET_OPERATORS else value)

    def _where(self, table: str, filters: Sequence[Filter]) -> Any:
        query = self.db.table(table)
        for item in filters:
            query = query.where(*self._arguments(item))
        return query

    def _read(self, step: Read) -> Any:
        named = {n: self._read(read).as_table(n) for n, read in step.named}
        query = self.db.table(named.get(step.table, step.table))
        for join in step.joins:
            add = {
                "inner": query.join,
                "left": query.left_join,
                "full": query.full_join,
            }[join.kind]
            query = add(named.get(join.table, join.table), on=join.on)
        for item in step.where:
            query = query.where(*self._arguments(item))
        if step.group_by:
            query = query.group_by(*step.group_by)
        if step.aggregates:
            query = query.aggregate(
                **{
                    a.alias: getattr(bidbms.fn, a.func)(a.column)
                    for a in step.aggregates
                }
            )
        for item in step.having:
            query = query.having(*self._arguments(item))
        query = query.select(*step.select)
        for column, way, nulls in step.order_by:
            if nulls == "last":
                query = query.order_by(column, way)
            else:
                query = query.order_by(column, way, nulls=nulls)
        if step.limit is not None:
            query = query.limit(step.limit)
        if step.offset is not None:
            query = query.offset(step.offset)
        return query

    def do_read(self, step: Read, tables: Tables) -> Outcome:
        columns = step.columns(tables)
        types = step.column_types(tables)
        rows = self._read(step).all()
        return Rows(columns, types, tuple(tuple(r[c] for c in columns) for r in rows))

    def do_count(self, step: Count, tables: Tables) -> Outcome:
        return Number(self._where(step.table, step.where).count())

    def do_insert(self, step: Insert, tables: Tables) -> Outcome:
        self.db.table(step.table).insert(**step.values)
        return Number(1)

    def do_insert_many(self, step: InsertMany, tables: Tables) -> Outcome:
        rows = [dict(row) for row in step.rows]
        return Number(self.db.table(step.table).insert_many(rows))

    def do_update(self, step: Update, tables: Tables) -> Outcome:
        if not step.where:
            return Number(self.db.table(step.table).update_all(**step.values))
        return Number(self._where(step.table, step.where).update(**step.values))

    def do_delete(self, step: Delete, tables: Tables) -> Outcome:
        if not step.where:
            return Number(self.db.table(step.table).delete_all())
        return Number(self._where(step.table, step.where).delete())

    def printed(self, step: Read | Count) -> tuple[str, list[Value]]:
        """The SQL bidbms prints for a read or a count, with its values."""
        if isinstance(step, Count):
            return self._where(step.table, step.where).sql(count=True)
        return self._read(step).sql()
