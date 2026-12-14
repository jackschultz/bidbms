"""A minimal CSV-backed database engine with primary keys and unique constraints."""

from __future__ import annotations

import csv
import keyword
import operator
import os
import re
import shutil
import tempfile
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path

TYPES: dict[str, type] = {"int": int, "str": str}
# Lowercase letters, digits and underscores, starting with a letter.
NAME = re.compile(r"[a-z][a-z0-9_]*")
STRUCTURE = "_structure"
STRUCTURE_COLUMNS: dict[str, type] = {
    "table": str,
    "column": str,
    "type": str,
}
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
OPERATORS: dict[str, Callable[[str | int, str | int], bool]] = {
    "=": operator.eq
}


class IntegrityError(ValueError):
    """Raised when a write violates a primary key or unique constraint."""


@dataclass(frozen=True)
class _TableSchema:
    columns: dict[str, type]
    primary_key: tuple[str, ...]
    unique: tuple[tuple[str, ...], ...] = ()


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


def _key_values(
    row: dict[str, str | int], cols: tuple[str, ...]
) -> tuple[str | int, ...]:
    return tuple(row[col] for col in cols)


def _format_key(
    cols: tuple[str, ...], values: tuple[str | int, ...]
) -> str:
    return ", ".join(f"{col}={val!r}" for col, val in zip(cols, values))


@dataclass(frozen=True)
class Query:
    """An immutable query bound to one table."""

    _db: BIDBMS = field(repr=False)
    _table: str
    _filters: tuple[tuple[str, str, str | int], ...] = ()
    _select: tuple[str, ...] | None = None

    def _table_path(self) -> Path:
        return self._db.data_dir / f"{self._table}.csv"

    def select(self, *columns: str) -> Query:
        return replace(self, _select=columns)

    def where(self, column: str, op: str, value: str | int) -> Query:
        return replace(
            self, _filters=self._filters + ((column, op, value),)
        )

    def sql(self) -> tuple[str, list[str | int]]:
        """Format this query as a SELECT and its parameters, for reading.

        Like .all(), it needs .select(...), so there is no hidden
        SELECT *. Nothing runs the result. Table and column names are
        written as given, not checked against _structure.csv or quoted,
        so a name that is an SQL keyword, such as table or order, makes
        SQL that PostgreSQL and SQLite reject.
        """
        cols = ", ".join(self._require_select("sql"))
        parts = [f"SELECT {cols} FROM {self._table}"]
        params: list[str | int] = []
        if self._filters:
            clauses = [f"{col} {op} ?" for col, op, _ in self._filters]
            parts.append("WHERE " + " AND ".join(clauses))
            params = [val for _, _, val in self._filters]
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
        self, columns: dict[str, type]
    ) -> tuple[str, ...]:
        selected = self._require_select("all")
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
        for col, op, val in self._filters:
            if op not in OPERATORS:
                supported = ", ".join(repr(k) for k in OPERATORS)
                raise ValueError(
                    f"Unsupported operator: {op!r} "
                    f"(supported: {supported})"
                )
            self._db._validate(columns, {col: val})

    def _matches(self, row: dict[str, str | int]) -> bool:
        return all(
            OPERATORS[op](row[col], val) for col, op, val in self._filters
        )

    def _require_mutable(self) -> None:
        if self._table in SYSTEM_TABLES:
            raise ValueError(f"Cannot modify {self._table} directly")

    def _require_no_select(self, method: str) -> None:
        if self._select is not None:
            raise ValueError(f"{method}() cannot be used with .select(...)")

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

    def insert(self, /, **values: str | int) -> dict[str, str | int]:
        self._require_mutable()
        self._require_no_select("insert")
        if self._filters:
            raise ValueError("insert() cannot be used with .where(...)")
        schema = self._resolve()
        row = self._db._prepare_row(schema.columns, values)
        self._db._check_insert_uniqueness(self._table_path(), schema, [row])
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
        self._require_no_select("insert_many")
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
            prepared.append(self._db._prepare_row(schema.columns, raw))
        if not prepared:
            return 0
        self._db._check_insert_uniqueness(
            self._table_path(), schema, prepared
        )
        with open(
            self._table_path(), "a", newline="", encoding="utf-8"
        ) as f:
            writer = csv.writer(f, lineterminator="\n")
            writer.writerows(row.values() for row in prepared)
        return len(prepared)

    def all(self) -> list[dict[str, str | int]]:
        schema = self._resolve()
        selected = self._resolve_select(schema.columns)
        self._validate_filters(schema.columns)
        return [
            {col: row[col] for col in selected}
            for row in self._db._scan(self._table_path(), schema.columns)
            if self._matches(row)
        ]

    def update(self, /, **values: str | int) -> int:
        self._require_mutable()
        self._require_no_select("update")
        if not self._filters:
            raise ValueError(
                "update() requires at least one .where(...); "
                "use .update_all(...) to update every row"
            )
        if not values:
            raise ValueError("update() requires at least one column value")
        schema = self._resolve()
        self._validate_filters(schema.columns)
        key_checks = self._validate_update_values(schema, values)
        return self._db._rewrite(
            self._table,
            self._table_path(),
            schema.columns,
            self._matches,
            values,
            key_checks,
        )

    def update_all(self, /, **values: str | int) -> int:
        self._require_mutable()
        self._require_no_select("update_all")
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
        self._require_no_select("delete")
        if not self._filters:
            raise ValueError(
                "delete() requires at least one .where(...); "
                "use .delete_all() to delete every row"
            )
        schema = self._resolve()
        self._validate_filters(schema.columns)
        return self._db._rewrite(
            self._table,
            self._table_path(),
            schema.columns,
            self._matches,
            None,
        )

    def delete_all(self) -> int:
        self._require_mutable()
        self._require_no_select("delete_all")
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
        for row in self._scan(
            self.data_dir / f"{STRUCTURE}.csv", STRUCTURE_COLUMNS
        ):
            if row["type"] not in TYPES:
                raise ValueError(f"Unsupported type: {row['type']}")
            table_columns = columns.setdefault(row["table"], {})
            table_columns[row["column"]] = TYPES[row["type"]]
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
                columns=cols, primary_key=primary_key, unique=tuple(unique)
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
        self, columns: dict[str, type], values: dict[str, str | int]
    ) -> dict[str, str | int]:
        self._validate(columns, values)
        missing = [c for c in columns if c not in values]
        if missing:
            raise ValueError(f"Missing columns: {missing}")
        return {col: values[col] for col in columns}

    def _check_insert_uniqueness(
        self,
        path: Path,
        schema: _TableSchema,
        rows: list[dict[str, str | int]],
    ) -> None:
        checks: list[tuple[str, tuple[str, ...]]] = [
            ("primary key", schema.primary_key),
            *(("unique key", cols) for cols in schema.unique),
        ]
        incoming: list[set[tuple[str | int, ...]]] = [set() for _ in checks]
        for row in rows:
            for idx, (label, cols) in enumerate(checks):
                key = _key_values(row, cols)
                if key in incoming[idx]:
                    raise IntegrityError(
                        f"Duplicate {label}: {_format_key(cols, key)}"
                    )
                incoming[idx].add(key)
        for existing in self._scan(path, schema.columns):
            for idx, (label, cols) in enumerate(checks):
                key = _key_values(existing, cols)
                if key in incoming[idx]:
                    raise IntegrityError(
                        f"Duplicate {label}: {_format_key(cols, key)}"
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

    def create_table(
        self,
        table: str,
        columns: dict[str, type],
        *,
        primary_key: str | tuple[str, ...],
        unique: list[str | tuple[str, ...]] | None = None,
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

        structure = self.data_dir / f"{STRUCTURE}.csv"
        keys = self.data_dir / f"{KEYS}.csv"
        if not structure.exists():
            self.data_dir.mkdir(parents=True, exist_ok=True)
            structure.write_text(
                ",".join(STRUCTURE_COLUMNS) + "\n", encoding="utf-8"
            )
            keys.write_text(",".join(KEYS_COLUMNS) + "\n", encoding="utf-8")
        schemas = self._load_schemas()
        if table in schemas:
            raise ValueError(f"Table already exists: {table}")
        path = self.data_dir / f"{table}.csv"
        with open(path, "x", newline="", encoding="utf-8") as f:
            csv.writer(f, lineterminator="\n").writerow(columns)
        with open(structure, "a", newline="", encoding="utf-8") as f:
            writer = csv.writer(f, lineterminator="\n")
            for col, col_type in columns.items():
                writer.writerow([table, col, col_type.__name__])
        table_keys = [
            ("primary", pk_cols),
            *(("unique", cols) for cols in unique_cols),
        ]
        with open(keys, "a", newline="", encoding="utf-8") as f:
            writer = csv.writer(f, lineterminator="\n")
            for number, (kind, key) in enumerate(table_keys, start=1):
                for position, col in enumerate(key, start=1):
                    writer.writerow([table, number, kind, position, col])

    def table(self, table: str) -> Query:
        return Query(self, table)
