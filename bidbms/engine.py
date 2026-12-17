"""A minimal CSV-backed database engine with keys, sequences, and a query planner."""

from __future__ import annotations

import csv
import keyword
import os
import re
import shutil
import tempfile
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from .executor import (
    DIRECTIONS,
    PATTERN_OPERATORS,
    SET_OPERATORS,
    PlanNode,
    build_count_plan,
    build_plan,
    execute_plan,
    format_plan,
    normalize_op,
    prepare_checks,
    row_matches,
    validate_filters,
    wrap_analyze,
)

TYPES: dict[str, type] = {"int": int, "str": str}
# Lowercase letters, digits and underscores, starting with a letter.
NAME = re.compile(r"[a-z][a-z0-9_]*")
STRUCTURE = "_structure"
STRUCTURE_COLUMNS: dict[str, type] = {
    "table": str,
    "column": str,
    "type": str,
    "default": str,
}
# A column default is empty (no default), nextval(<sequence>), an int
# literal, or a SQL single-quoted string literal ('' for empty string).
NEXTVAL = re.compile(r"nextval\(([a-z][a-z0-9_]*)\)")
# One row per column of each key: a table's primary key is constraint 1,
# kind "primary", and each unique rule after it is kind "unique".
KEYS = "_keys"
KEYS_COLUMNS: dict[str, type] = {
    "table": str,
    "constraint": int,
    "kind": str,
    "position": int,
    "column": str,
}
SEQUENCES = "_sequences"
SEQUENCE_COLUMNS: dict[str, type] = {
    "name": str,
    "last_value": int,
    "is_called": str,
}


class IntegrityError(ValueError):
    """Raised when a write violates a primary key or unique constraint."""


@dataclass(frozen=True)
class _TableSchema:
    columns: dict[str, type]
    primary_key: tuple[str, ...]
    unique: tuple[tuple[str, ...], ...] = ()
    # Column name -> sequence name for nextval(<sequence>) defaults.
    sequence_defaults: dict[str, str] = field(default_factory=dict)
    # Column name -> static int or str default value.
    static_defaults: dict[str, str | int] = field(default_factory=dict)


SYSTEM_TABLES: dict[str, _TableSchema] = {
    STRUCTURE: _TableSchema(
        columns=STRUCTURE_COLUMNS,
        primary_key=("table", "column"),
    ),
    KEYS: _TableSchema(
        columns=KEYS_COLUMNS,
        primary_key=("table", "constraint", "position"),
        unique=(("table", "constraint", "column"),),
    ),
    SEQUENCES: _TableSchema(
        columns=SEQUENCE_COLUMNS,
        primary_key=("name",),
    ),
}


def _validate_name(kind: str, name: str) -> None:
    if not NAME.fullmatch(name) or keyword.iskeyword(name):
        raise ValueError(f"Bad {kind} name: {name}")


def _normalize_key(
    kind: str, cols: str | tuple[str, ...], columns: dict[str, type]
) -> tuple[str, ...]:
    if isinstance(cols, str):
        key = (cols,)
    elif isinstance(cols, tuple):
        if not cols:
            raise ValueError(f"{kind} requires at least one column")
        for col in cols:
            if not isinstance(col, str):
                raise TypeError(f"{kind} column names must be str")
        key = cols
    else:
        raise TypeError(f"{kind} must be a column name or tuple of column names")
    seen: set[str] = set()
    for col in key:
        if col not in columns:
            raise ValueError(f"Unknown column in {kind}: {col}")
        if col in seen:
            raise ValueError(f"Duplicate column in {kind}: {col}")
        seen.add(col)
    return key


def _normalize_unique(
    unique: list[str | tuple[str, ...]] | None,
    columns: dict[str, type],
) -> tuple[tuple[str, ...], ...]:
    if unique is None:
        return ()
    if not isinstance(unique, list):
        raise TypeError(
            "unique must be a list of column names or composite tuples, "
            "e.g. unique=['email'] or unique=[('title', 'author', 'copy')]"
        )
    return tuple(_normalize_key("unique", item, columns) for item in unique)


def _normalize_defaults(
    defaults: dict[str, Sequence | int | str] | None,
    columns: dict[str, type],
) -> tuple[dict[str, str], dict[str, str | int]]:
    if defaults is None:
        return {}, {}
    if not isinstance(defaults, dict):
        raise TypeError(
            "defaults must map column names to sequences or literal values, "
            "e.g. defaults={'id': db.sequence('item_numbers'), 'copy': 1}"
        )
    seq_defaults: dict[str, str] = {}
    static_defaults: dict[str, str | int] = {}
    for col, val in defaults.items():
        if col not in columns:
            raise ValueError(f"Unknown column in defaults: {col}")
        if isinstance(val, Sequence):
            if columns[col] is not int:
                raise TypeError(
                    f"A sequence default needs an int column: {col}"
                )
            seq_defaults[col] = val._name
        elif type(val) is columns[col]:
            static_defaults[col] = val
        elif columns[col] is int:
            raise TypeError(f"Default for {col} must be int or Sequence")
        else:
            raise TypeError(f"Default for {col} must be str")
    return seq_defaults, static_defaults


def _format_default(
    seq_defaults: dict[str, str],
    static_defaults: dict[str, str | int],
    col: str,
) -> str:
    if col in seq_defaults:
        return f"nextval({seq_defaults[col]})"
    if col in static_defaults:
        val = static_defaults[col]
        if type(val) is int:
            return str(val)
        return "'" + val.replace("'", "''") + "'"
    return ""


def _parse_default(
    raw: str, col_type: type
) -> tuple[str | None, str | int | None]:
    if raw == "":
        return None, None
    match = NEXTVAL.fullmatch(raw)
    if match is not None:
        if col_type is not int:
            raise ValueError(f"Unsupported default: {raw}")
        return match.group(1), None
    if col_type is int:
        try:
            return None, int(raw)
        except ValueError as exc:
            raise ValueError(f"Unsupported default: {raw}") from exc
    if len(raw) >= 2 and raw.startswith("'") and raw.endswith("'"):
        inner = raw[1:-1]
        if "'" not in inner.replace("''", ""):
            return None, inner.replace("''", "'")
    raise ValueError(f"Unsupported default: {raw}")


def _key_values(
    row: dict[str, str | int], cols: tuple[str, ...]
) -> tuple[str | int, ...]:
    return tuple(row[col] for col in cols)


def _format_key(
    cols: tuple[str, ...], values: tuple[str | int, ...]
) -> str:
    return ", ".join(f"{col}={val!r}" for col, val in zip(cols, values))


@dataclass(frozen=True)
class Sequence:
    """A named counter in _sequences.csv. No table owns it, and it is
    never a key. A column uses one only as its default."""

    _db: BIDBMS = field(repr=False)
    _name: str

    def next(self) -> int:
        """Advance the counter and return its next value.

        The bare counter: it does not look at any table, so after a
        set() back it can return a value a row already holds.
        """
        last_value, is_called = self._db._read_sequence(self._name)
        value = last_value + 1 if is_called else last_value
        self._db._write_sequence(self._name, value, True)
        return value

    def current(self) -> int:
        """Return the last value handed out by this sequence."""
        last_value, is_called = self._db._read_sequence(self._name)
        if not is_called:
            raise ValueError(
                f"Sequence has not been called yet: {self._name}"
            )
        return last_value

    def set(self, value: int) -> None:
        """Set the sequence's last_value (next() will return value + 1)."""
        if type(value) is not int:
            raise TypeError("set() takes an int")
        self._db._read_sequence(self._name)
        self._db._write_sequence(self._name, value, True)


@dataclass(frozen=True)
class Query:
    """An immutable query bound to one table."""

    _db: BIDBMS = field(repr=False)
    _table: str
    _filters: tuple[tuple[str, str, Any], ...] = ()
    _select: tuple[str, ...] | None = None
    _order_by: tuple[tuple[str, str], ...] = ()
    _limit: int | None = None
    _offset: int | None = None

    def _table_path(self) -> Path:
        return self._db.data_dir / f"{self._table}.csv"

    def select(self, *columns: str) -> Query:
        return replace(self, _select=columns)

    def where(self, column: str, op: str, value: Any) -> Query:
        stored = (
            tuple(value)
            if isinstance(value, (list, set, frozenset))
            else value
        )
        return replace(
            self, _filters=self._filters + ((column, op, stored),)
        )

    def order_by(self, column: str, direction: str = "asc") -> Query:
        return replace(
            self, _order_by=self._order_by + ((column, direction),)
        )

    def limit(self, n: int) -> Query:
        return replace(self, _limit=n)

    def offset(self, n: int) -> Query:
        return replace(self, _offset=n)

    def _validate_order_by_shape(self) -> tuple[tuple[str, str], ...]:
        normalized: list[tuple[str, str]] = []
        for col, direction in self._order_by:
            if not isinstance(col, str):
                raise TypeError("order_by() column name must be str")
            if not isinstance(direction, str):
                raise TypeError("order_by() direction must be str")
            low = direction.lower()
            if low not in DIRECTIONS:
                raise ValueError(
                    f"Unsupported sort direction: {direction!r} "
                    "(expected 'asc' or 'desc')"
                )
            normalized.append((col, low))
        return tuple(normalized)

    def _validate_order_by(
        self, columns: dict[str, type]
    ) -> tuple[tuple[str, str], ...]:
        normalized = self._validate_order_by_shape()
        for col, _ in normalized:
            if col not in columns:
                raise ValueError(f"Unknown column: {col}")
        return normalized

    def _validate_bound(self, name: str, value: int | None) -> int | None:
        if value is None:
            return None
        if type(value) is not int:
            raise TypeError(f"{name}() requires a non-negative int")
        if value < 0:
            raise ValueError(f"{name}() requires a non-negative int")
        return value

    def sql(self, *, count: bool = False) -> tuple[str, list[str | int]]:
        """Format this query as a SELECT and its parameters, for reading.

        Like .all(), it needs .select(...) unless count=True. Nothing runs
        the result. Table and column names are written as given, not checked
        against _structure.csv or quoted, so a name that is an SQL keyword,
        such as table or order, makes SQL that PostgreSQL and SQLite reject.
        """
        if count:
            self._require_no_read_clauses("sql(count=True)")
            parts = [f"SELECT COUNT(*) FROM {self._table}"]
            order_terms: tuple[tuple[str, str], ...] = ()
            limit_val: int | None = None
            offset_val: int | None = None
        else:
            cols = ", ".join(self._require_select("sql"))
            order_terms = self._validate_order_by_shape()
            limit_val = self._validate_bound("limit", self._limit)
            offset_val = self._validate_bound("offset", self._offset)
            parts = [f"SELECT {cols} FROM {self._table}"]

        params: list[str | int] = []
        if self._filters:
            clauses: list[str] = []
            for col, raw_op, val in self._filters:
                if not isinstance(col, str):
                    raise TypeError("Column name must be str")
                op = normalize_op(raw_op)
                if op in SET_OPERATORS:
                    if not isinstance(val, (list, tuple, set, frozenset)):
                        raise TypeError(
                            f"{op!r} requires a list, tuple, or set"
                        )
                    if not val:
                        clauses.append("1 = 0" if op == "in" else "1 = 1")
                    else:
                        marks = ", ".join("?" for _ in val)
                        clauses.append(f"{col} {op.upper()} ({marks})")
                        params.extend(val)
                elif op in PATTERN_OPERATORS:
                    clauses.append(f"{col} {op.upper()} ?")
                    params.append(val)
                else:
                    clauses.append(f"{col} {op} ?")
                    params.append(val)
            parts.append("WHERE " + " AND ".join(clauses))
        if order_terms:
            terms = ", ".join(
                f"{col} {direction.upper()}"
                for col, direction in order_terms
            )
            parts.append("ORDER BY " + terms)
        if limit_val is not None:
            parts.append(f"LIMIT {limit_val}")
        if offset_val is not None:
            parts.append(f"OFFSET {offset_val}")
        return " ".join(parts), params

    def _resolve(self) -> _TableSchema:
        schemas = self._db._load_schemas()
        if self._table not in schemas:
            raise ValueError(f"Unknown table: {self._table}")
        return schemas[self._table]

    def _require_select(self, method: str) -> tuple[str, ...]:
        """Check the select's shape, which needs no disk read."""
        if self._select is None:
            raise ValueError(
                f"{method}() requires .select(...); "
                "pass .select('*') to return all columns"
            )
        if not self._select:
            raise ValueError(
                "select() requires at least one column (or '*')"
            )
        for col in self._select:
            if not isinstance(col, str):
                raise TypeError("Column names must be str")
        if "*" in self._select and len(self._select) > 1:
            raise ValueError(
                "select('*') cannot be combined with other columns"
            )
        return self._select

    def _resolve_select(
        self, columns: dict[str, type], method: str = "all"
    ) -> tuple[str, ...]:
        selected = self._require_select(method)
        if selected == ("*",):
            return tuple(columns)
        seen: set[str] = set()
        for col in selected:
            if col not in columns:
                raise ValueError(f"Unknown column: {col}")
            if col in seen:
                raise ValueError(f"Duplicate column in select(): {col}")
            seen.add(col)
        return selected

    def _validate_filters(self, columns: dict[str, type]) -> None:
        validate_filters(columns, self._filters)

    def _require_mutable(self) -> None:
        if self._table in SYSTEM_TABLES:
            raise ValueError(f"Cannot modify {self._table} directly")

    def _require_no_read_clauses(self, method: str) -> None:
        if self._select is not None:
            raise ValueError(f"{method}() cannot be used with .select(...)")
        if self._order_by:
            raise ValueError(
                f"{method}() cannot be used with .order_by(...)"
            )
        if self._limit is not None:
            raise ValueError(f"{method}() cannot be used with .limit(...)")
        if self._offset is not None:
            raise ValueError(f"{method}() cannot be used with .offset(...)")

    def _validate_update_values(
        self, schema: _TableSchema, values: dict[str, str | int]
    ) -> tuple[tuple[str, tuple[str, ...]], ...]:
        self._db._validate(schema.columns, values)
        all_keys = (
            ("primary key", schema.primary_key),
            *(("unique key", cols) for cols in schema.unique),
        )
        return tuple(
            (label, cols)
            for label, cols in all_keys
            if any(col in values for col in cols)
        )

    def _plan_read(
        self, method: str, *, limit_override: int | None = None
    ) -> PlanNode:
        schema = self._resolve()
        selected = self._resolve_select(schema.columns, method)
        self._validate_filters(schema.columns)
        order_terms = self._validate_order_by(schema.columns)
        limit_val = self._validate_bound("limit", self._limit)
        offset_val = self._validate_bound("offset", self._offset)
        if limit_override is not None:
            limit_val = (
                limit_override
                if limit_val is None
                else min(limit_val, limit_override)
            )
        return build_plan(
            path=self._table_path(),
            table=self._table,
            columns=schema.columns,
            selected=selected,
            filters=self._filters,
            order_by=order_terms,
            offset=offset_val,
            limit=limit_val,
        )

    def _plan_count(self, method: str) -> PlanNode:
        self._require_no_read_clauses(method)
        schema = self._resolve()
        self._validate_filters(schema.columns)
        return build_count_plan(
            path=self._table_path(),
            table=self._table,
            columns=schema.columns,
            filters=self._filters,
        )

    def insert(self, /, **values: str | int) -> dict[str, str | int]:
        self._require_mutable()
        self._require_no_read_clauses("insert")
        if self._filters:
            raise ValueError("insert() cannot be used with .where(...)")
        schema = self._resolve()
        row = self._db._prepare_row(schema, values)
        [row] = self._db._check_and_fill(self._table_path(), schema, [row])
        with open(
            self._table_path(), "a", newline="", encoding="utf-8"
        ) as f:
            writer = csv.writer(f, lineterminator="\n")
            writer.writerow(row.values())
        return row

    def insert_many(
        self, rows: Iterable[dict[str, str | int]]
    ) -> int:
        self._require_mutable()
        self._require_no_read_clauses("insert_many")
        if self._filters:
            raise ValueError(
                "insert_many() cannot be used with .where(...)"
            )
        if isinstance(rows, (str, bytes, dict)):
            raise TypeError("rows must be an iterable of row dicts")
        schema = self._resolve()
        prepared: list[dict[str, str | int]] = []
        for raw in rows:
            if not isinstance(raw, dict):
                raise TypeError("Each row must be a dict")
            prepared.append(self._db._prepare_row(schema, raw))
        if not prepared:
            return 0
        prepared = self._db._check_and_fill(
            self._table_path(), schema, prepared
        )
        with open(
            self._table_path(), "a", newline="", encoding="utf-8"
        ) as f:
            writer = csv.writer(f, lineterminator="\n")
            writer.writerows(row.values() for row in prepared)
        return len(prepared)

    def all(self) -> list[dict[str, str | int]]:
        plan = self._plan_read("all")
        return execute_plan(plan)

    def first(self) -> dict[str, str | int] | None:
        """Return the first row produced by the plan (LIMIT 1), or None."""
        plan = self._plan_read("first", limit_override=1)
        rows = execute_plan(plan)
        return rows[0] if rows else None

    def count(self) -> int:
        plan = self._plan_count("count")
        [row] = execute_plan(plan)
        return int(row["count"])

    def explain(
        self, *, analyze: bool = False, count: bool = False
    ) -> str:
        """Build and format the query plan (runs and times it if analyze=True).

        Without analyze, reads _structure.csv to validate and build the plan
        without opening the table CSV file.
        """
        plan = (
            self._plan_count("explain(count=True)")
            if count
            else self._plan_read("explain")
        )
        if analyze:
            plan = wrap_analyze(plan)
            execute_plan(plan)
        return format_plan(plan)

    def update(self, /, **values: str | int) -> int:
        self._require_mutable()
        self._require_no_read_clauses("update")
        if not self._filters:
            raise ValueError(
                "update() requires at least one .where(...); "
                "use .update_all(...) to update every row"
            )
        if not values:
            raise ValueError("update() requires at least one column value")
        schema = self._resolve()
        self._validate_filters(schema.columns)
        checks = prepare_checks(self._filters)
        key_checks = self._validate_update_values(schema, values)
        return self._db._rewrite(
            self._table,
            self._table_path(),
            schema.columns,
            lambda row: row_matches(row, checks),
            values,
            key_checks,
        )

    def update_all(self, /, **values: str | int) -> int:
        self._require_mutable()
        self._require_no_read_clauses("update_all")
        if self._filters:
            raise ValueError(
                "update_all() cannot be used with .where(...); "
                "use .update(...) instead"
            )
        if not values:
            raise ValueError(
                "update_all() requires at least one column value"
            )
        schema = self._resolve()
        key_checks = self._validate_update_values(schema, values)
        return self._db._rewrite(
            self._table,
            self._table_path(),
            schema.columns,
            lambda _row: True,
            values,
            key_checks,
        )

    def delete(self) -> int:
        self._require_mutable()
        self._require_no_read_clauses("delete")
        if not self._filters:
            raise ValueError(
                "delete() requires at least one .where(...); "
                "use .delete_all() to delete every row"
            )
        schema = self._resolve()
        self._validate_filters(schema.columns)
        checks = prepare_checks(self._filters)
        return self._db._rewrite(
            self._table,
            self._table_path(),
            schema.columns,
            lambda row: row_matches(row, checks),
            None,
        )

    def delete_all(self) -> int:
        self._require_mutable()
        self._require_no_read_clauses("delete_all")
        if self._filters:
            raise ValueError(
                "delete_all() cannot be used with .where(...); "
                "use .delete() instead"
            )
        schema = self._resolve()
        return self._db._rewrite(
            self._table,
            self._table_path(),
            schema.columns,
            lambda _row: True,
            None,
        )


class BIDBMS:
    def __init__(self, data_dir: str | Path) -> None:
        self.data_dir = Path(data_dir)

    def _load_schemas(self) -> dict[str, _TableSchema]:
        columns: dict[str, dict[str, type]] = {}
        seq_defaults: dict[str, dict[str, str]] = {}
        static_defaults: dict[str, dict[str, str | int]] = {}
        for row in self._scan(
            self.data_dir / f"{STRUCTURE}.csv", STRUCTURE_COLUMNS
        ):
            if row["type"] not in TYPES:
                raise ValueError(f"Unsupported type: {row['type']}")
            col_type = TYPES[row["type"]]
            table_columns = columns.setdefault(row["table"], {})
            table_columns[row["column"]] = col_type
            seq_name, static_val = _parse_default(row["default"], col_type)
            if seq_name is not None:
                seq_defaults.setdefault(row["table"], {})[row["column"]] = (
                    seq_name
                )
            elif static_val is not None:
                static_defaults.setdefault(row["table"], {})[
                    row["column"]
                ] = static_val
        constraints: dict[str, dict[int, list[dict[str, str | int]]]] = {}
        for row in self._scan(self.data_dir / f"{KEYS}.csv", KEYS_COLUMNS):
            table_constraints = constraints.setdefault(row["table"], {})
            table_constraints.setdefault(row["constraint"], []).append(row)
        schemas = dict(SYSTEM_TABLES)
        for table, cols in columns.items():
            primary_key: tuple[str, ...] = ()
            unique: list[tuple[str, ...]] = []
            for _, key_rows in sorted(constraints[table].items()):
                key_rows.sort(key=lambda r: r["position"])
                key = tuple(r["column"] for r in key_rows)
                if key_rows[0]["kind"] == "primary":
                    primary_key = key
                else:
                    unique.append(key)
            schemas[table] = _TableSchema(
                columns=cols,
                primary_key=primary_key,
                unique=tuple(unique),
                sequence_defaults=seq_defaults.get(table, {}),
                static_defaults=static_defaults.get(table, {}),
            )
        return schemas

    def _validate(
        self, columns: dict[str, type], values: dict
    ) -> None:
        for col, val in values.items():
            if col not in columns:
                raise ValueError(f"Unknown column: {col}")
            if type(val) is not columns[col]:
                raise TypeError(
                    f"{col} must be {columns[col].__name__}"
                )

    def _prepare_row(
        self,
        schema: _TableSchema,
        values: dict[str, str | int],
    ) -> dict[str, str | int]:
        self._validate(schema.columns, values)
        missing = [
            c
            for c in schema.columns
            if c not in values
            and c not in schema.sequence_defaults
            and c not in schema.static_defaults
        ]
        if missing:
            raise ValueError(f"Missing columns: {missing}")
        row: dict[str, str | int] = {}
        for col in schema.columns:
            if col in values:
                row[col] = values[col]
            elif col in schema.static_defaults:
                row[col] = schema.static_defaults[col]
        return row

    def _check_and_fill(
        self,
        path: Path,
        schema: _TableSchema,
        rows: list[dict[str, str | int]],
    ) -> list[dict[str, str | int]]:
        """Check the new rows' keys and fill sequence defaults, reading the
        table once, then return the rows in column order.

        A sequence default hands out the next free number at or after its
        sequence's next candidate. The read that checks keys also collects
        the numbers its column already holds at or above that candidate, and
        filling skips those. Nothing is written until every check passes,
        and the sequence is written before rows are appended, so a crash in
        between leaves a gap, never a repeated number.
        """
        checks: list[tuple[str, tuple[str, ...]]] = [
            ("primary key", schema.primary_key),
            *(("unique key", cols) for cols in schema.unique),
        ]
        # Keys whose columns are all given (including static defaults). A key
        # containing a sequence-filled column is unique by how filling picks.
        incoming: list[set[tuple[str | int, ...]]] = [set() for _ in checks]
        for row in rows:
            for idx, (label, cols) in enumerate(checks):
                if not all(col in row for col in cols):
                    continue
                key = _key_values(row, cols)
                if key in incoming[idx]:
                    raise IntegrityError(
                        f"Duplicate {label}: {_format_key(cols, key)}"
                    )
                incoming[idx].add(key)

        to_fill = [
            col
            for col in schema.sequence_defaults
            if any(col not in r for r in rows)
        ]
        counters: dict[str, int] = {}
        for col in to_fill:
            seq = schema.sequence_defaults[col]
            if seq not in counters:
                last_value, is_called = self._read_sequence(seq)
                counters[seq] = last_value + 1 if is_called else last_value
        # Numbers a default must skip: those supplied in this batch, and,
        # from the read below, those the table holds at or above the candidate.
        taken = {col: {r[col] for r in rows if col in r} for col in to_fill}

        thresholds = [
            (col, counters[schema.sequence_defaults[col]]) for col in to_fill
        ]
        if any(incoming) or to_fill:
            for existing in self._scan(path, schema.columns):
                for idx, (label, cols) in enumerate(checks):
                    if not incoming[idx]:
                        continue
                    key = _key_values(existing, cols)
                    if key in incoming[idx]:
                        raise IntegrityError(
                            f"Duplicate {label}: {_format_key(cols, key)}"
                        )
                for col, candidate in thresholds:
                    if existing[col] >= candidate:
                        taken[col].add(existing[col])

        last_assigned: dict[str, int] = {}
        filled: list[dict[str, str | int]] = []
        for row in rows:
            row = dict(row)
            for col in to_fill:
                if col in row:
                    continue
                seq = schema.sequence_defaults[col]
                value = counters[seq]
                while value in taken[col]:
                    value += 1
                row[col] = value
                taken[col].add(value)
                last_assigned[seq] = value
                counters[seq] = value + 1
            filled.append({col: row[col] for col in schema.columns})
        for seq, last_value in last_assigned.items():
            self._write_sequence(seq, last_value, True)
        return filled

    def _read_sequence(self, name: str) -> tuple[int, bool]:
        for row in self._scan(
            self.data_dir / f"{SEQUENCES}.csv", SEQUENCE_COLUMNS
        ):
            if row["name"] == name:
                if row["is_called"] not in ("true", "false"):
                    raise ValueError(
                        f"Bad is_called for sequence {name}: {row['is_called']}"
                    )
                return row["last_value"], row["is_called"] == "true"
        raise ValueError(f"Unknown sequence: {name}")

    def _write_sequence(
        self, name: str, last_value: int, is_called: bool
    ) -> None:
        self._rewrite(
            SEQUENCES,
            self.data_dir / f"{SEQUENCES}.csv",
            SEQUENCE_COLUMNS,
            lambda row: row["name"] == name,
            {
                "last_value": last_value,
                "is_called": "true" if is_called else "false",
            },
        )

    def _scan(
        self, path: Path, columns: dict[str, type]
    ) -> Iterator[dict[str, str | int]]:
        with open(path, newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            if reader.fieldnames != list(columns):
                raise ValueError(
                    f"{path.name} header {reader.fieldnames} "
                    f"does not match structure {list(columns)}"
                )
            for row in reader:
                yield {c: columns[c](row[c]) for c in columns}

    def _rewrite(
        self,
        table: str,
        path: Path,
        columns: dict[str, type],
        matches: Callable[[dict[str, str | int]], bool],
        updates: dict[str, str | int] | None = None,
        key_checks: tuple[tuple[str, tuple[str, ...]], ...] = (),
    ) -> int:
        tmp_path: Path | None = None
        count = 0
        seen: list[set[tuple[str | int, ...]]] = [set() for _ in key_checks]
        try:
            with tempfile.NamedTemporaryFile(
                "w",
                newline="",
                encoding="utf-8",
                dir=self.data_dir,
                prefix=f".{table}.",
                suffix=".tmp",
                delete=False,
            ) as out:
                tmp_path = Path(out.name)
                writer = csv.writer(out, lineterminator="\n")
                writer.writerow(columns)
                for row in self._scan(path, columns):
                    if matches(row):
                        count += 1
                        if updates is None:
                            continue
                        row = {**row, **updates}
                    for idx, (label, cols) in enumerate(key_checks):
                        key = _key_values(row, cols)
                        if key in seen[idx]:
                            raise IntegrityError(
                                f"Duplicate {label}: "
                                f"{_format_key(cols, key)}"
                            )
                        seen[idx].add(key)
                    writer.writerow(row.values())
                out.flush()
            shutil.copymode(path, tmp_path)
            os.replace(tmp_path, path)
        except BaseException:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
            raise
        return count

    def _ensure_catalog(self) -> None:
        structure = self.data_dir / f"{STRUCTURE}.csv"
        if structure.exists():
            return
        self.data_dir.mkdir(parents=True, exist_ok=True)
        # _structure.csv last: its existence marks a finished catalog.
        for name, columns in (
            (KEYS, KEYS_COLUMNS),
            (SEQUENCES, SEQUENCE_COLUMNS),
            (STRUCTURE, STRUCTURE_COLUMNS),
        ):
            (self.data_dir / f"{name}.csv").write_text(
                ",".join(columns) + "\n", encoding="utf-8"
            )

    def create_sequence(self, name: str, *, start: int = 1) -> Sequence:
        _validate_name("sequence", name)
        if type(start) is not int:
            raise TypeError("start must be int")
        self._ensure_catalog()
        path = self.data_dir / f"{SEQUENCES}.csv"
        if any(row["name"] == name for row in self._scan(path, SEQUENCE_COLUMNS)):
            raise ValueError(f"Sequence already exists: {name}")
        with open(path, "a", newline="", encoding="utf-8") as f:
            csv.writer(f, lineterminator="\n").writerow([name, start, "false"])
        return Sequence(self, name)

    def sequence(self, name: str) -> Sequence:
        return Sequence(self, name)

    def create_table(
        self,
        table: str,
        columns: dict[str, type],
        *,
        primary_key: str | tuple[str, ...],
        unique: list[str | tuple[str, ...]] | None = None,
        defaults: dict[str, Sequence | int | str] | None = None,
    ) -> None:
        _validate_name("table", table)
        if not columns:
            raise ValueError("A table needs at least one column")
        for col, col_type in columns.items():
            _validate_name("column", col)
            if col_type not in TYPES.values():
                raise ValueError(
                    f"Unsupported type for {col}: {col_type}"
                )
        pk_cols = _normalize_key("primary_key", primary_key, columns)
        unique_cols = _normalize_unique(unique, columns)
        seq_defaults, static_defaults = _normalize_defaults(defaults, columns)
        # A primary key filled from a sequence is unique because of the
        # sequence, so it says nothing about whether the data repeats.
        filled_pk = len(pk_cols) == 1 and pk_cols[0] in seq_defaults
        data_unique = [cols for cols in unique_cols if pk_cols[0] not in cols]
        if filled_pk and not data_unique:
            raise ValueError(
                "A primary key filled from a sequence does not keep the data "
                f"unique; declare unique=[...] on columns other than "
                f"{pk_cols[0]} that make a row distinct"
            )

        self._ensure_catalog()
        if table in self._load_schemas():
            raise ValueError(f"Table already exists: {table}")
        known = {
            row["name"]
            for row in self._scan(
                self.data_dir / f"{SEQUENCES}.csv", SEQUENCE_COLUMNS
            )
        }
        for name in seq_defaults.values():
            if name not in known:
                raise ValueError(f"Unknown sequence: {name}")
        path = self.data_dir / f"{table}.csv"
        with open(path, "x", newline="", encoding="utf-8") as f:
            csv.writer(f, lineterminator="\n").writerow(columns)
        structure = self.data_dir / f"{STRUCTURE}.csv"
        with open(structure, "a", newline="", encoding="utf-8") as f:
            writer = csv.writer(f, lineterminator="\n")
            for col, col_type in columns.items():
                default = _format_default(seq_defaults, static_defaults, col)
                writer.writerow([table, col, col_type.__name__, default])
        table_keys = [
            ("primary", pk_cols),
            *(("unique", cols) for cols in unique_cols),
        ]
        keys = self.data_dir / f"{KEYS}.csv"
        with open(keys, "a", newline="", encoding="utf-8") as f:
            writer = csv.writer(f, lineterminator="\n")
            for number, (kind, key) in enumerate(table_keys, start=1):
                for position, col in enumerate(key, start=1):
                    writer.writerow([table, number, kind, position, col])

    def table(self, table: str) -> Query:
        return Query(self, table)
