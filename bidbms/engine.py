"""A minimal CSV-backed database engine with a structure table."""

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
OPERATORS: dict[str, Callable[[str | int, str | int], bool]] = {
    "=": operator.eq
}


def _validate_name(kind: str, name: str) -> None:
    if not NAME.fullmatch(name) or keyword.iskeyword(name):
        raise ValueError(f"Bad {kind} name: {name}")


@dataclass(frozen=True)
class Query:
    """An immutable table handle and query bound to one table."""

    _db: BIDBMS = field(repr=False)
    _table: str
    _path: Path = field(repr=False)
    _columns: dict[str, type] = field(repr=False)
    _filters: tuple[tuple[str, str, str | int], ...] = ()

    def where(self, column: str, op: str, value: str | int) -> Query:
        if op not in OPERATORS:
            supported = ", ".join(repr(k) for k in OPERATORS)
            raise ValueError(
                f"Unsupported operator: {op!r} (supported: {supported})"
            )
        self._db._validate(self._columns, {column: value})
        return replace(
            self, _filters=self._filters + ((column, op, value),)
        )

    def _matches(self, row: dict[str, str | int]) -> bool:
        return all(
            OPERATORS[op](row[col], val) for col, op, val in self._filters
        )

    def _require_mutable(self) -> None:
        if self._table == STRUCTURE:
            raise ValueError("Cannot modify _structure directly")

    def insert(self, /, **values: str | int) -> dict[str, str | int]:
        self._require_mutable()
        if self._filters:
            raise ValueError("insert() cannot be used with .where(...)")
        ordered = self._db._prepare_row(self._columns, values)
        with open(self._path, "a", newline="", encoding="utf-8") as f:
            writer = csv.writer(f, lineterminator="\n")
            writer.writerow(ordered)
        return dict(zip(self._columns, ordered))

    def insert_many(
        self, rows: Iterable[dict[str, str | int]]
    ) -> int:
        self._require_mutable()
        if self._filters:
            raise ValueError(
                "insert_many() cannot be used with .where(...)"
            )
        if isinstance(rows, (str, bytes, dict)):
            raise TypeError("rows must be an iterable of row dicts")
        prepared: list[list[str | int]] = []
        for raw in rows:
            if not isinstance(raw, dict):
                raise TypeError("Each row must be a dict")
            prepared.append(self._db._prepare_row(self._columns, raw))
        if not prepared:
            return 0
        with open(self._path, "a", newline="", encoding="utf-8") as f:
            writer = csv.writer(f, lineterminator="\n")
            writer.writerows(prepared)
        return len(prepared)

    def all(self) -> list[dict[str, str | int]]:
        return [
            row
            for row in self._db._scan(self._path, self._columns)
            if self._matches(row)
        ]

    def update(self, /, **values: str | int) -> int:
        self._require_mutable()
        if not self._filters:
            raise ValueError(
                "update() requires at least one .where(...); "
                "use .update_all(...) to update every row"
            )
        if not values:
            raise ValueError("update() requires at least one column value")
        self._db._validate(self._columns, values)
        return self._db._rewrite(
            self._table, self._path, self._columns, self._matches, values
        )

    def update_all(self, /, **values: str | int) -> int:
        self._require_mutable()
        if self._filters:
            raise ValueError(
                "update_all() cannot be used with .where(...); "
                "use .update(...) instead"
            )
        if not values:
            raise ValueError(
                "update_all() requires at least one column value"
            )
        self._db._validate(self._columns, values)
        return self._db._rewrite(
            self._table,
            self._path,
            self._columns,
            lambda _row: True,
            values,
        )

    def delete(self) -> int:
        self._require_mutable()
        if not self._filters:
            raise ValueError(
                "delete() requires at least one .where(...); "
                "use .delete_all() to delete every row"
            )
        return self._db._rewrite(
            self._table, self._path, self._columns, self._matches, None
        )

    def delete_all(self) -> int:
        self._require_mutable()
        if self._filters:
            raise ValueError(
                "delete_all() cannot be used with .where(...); "
                "use .delete() instead"
            )
        return self._db._rewrite(
            self._table,
            self._path,
            self._columns,
            lambda _row: True,
            None,
        )


class BIDBMS:
    def __init__(self, data_dir: str | Path) -> None:
        self.data_dir = Path(data_dir)

    def _load_structure(self) -> dict[str, dict[str, type]]:
        structure = self.data_dir / f"{STRUCTURE}.csv"
        tables: dict[str, dict[str, type]] = {
            STRUCTURE: STRUCTURE_COLUMNS
        }
        for row in self._scan(structure, STRUCTURE_COLUMNS):
            if row["type"] not in TYPES:
                raise ValueError(f"Unsupported type: {row['type']}")
            columns = tables.setdefault(row["table"], {})
            columns[row["column"]] = TYPES[row["type"]]
        return tables

    def _path(
        self, table: str, tables: dict[str, dict[str, type]]
    ) -> Path:
        if table not in tables:
            raise ValueError(f"Unknown table: {table}")
        return self.data_dir / f"{table}.csv"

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
    ) -> list[str | int]:
        self._validate(columns, values)
        missing = [c for c in columns if c not in values]
        if missing:
            raise ValueError(f"Missing columns: {missing}")
        return [values[col] for col in columns]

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
    ) -> int:
        tmp_path: Path | None = None
        count = 0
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
        self, table: str, columns: dict[str, type]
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
        structure = self.data_dir / f"{STRUCTURE}.csv"
        if not structure.exists():
            self.data_dir.mkdir(parents=True, exist_ok=True)
            structure.write_text(
                ",".join(STRUCTURE_COLUMNS) + "\n", encoding="utf-8"
            )
        tables = self._load_structure()
        if table in tables:
            raise ValueError(f"Table already exists: {table}")
        path = self.data_dir / f"{table}.csv"
        with open(path, "x", newline="", encoding="utf-8") as f:
            csv.writer(f, lineterminator="\n").writerow(columns)
        with open(structure, "a", newline="", encoding="utf-8") as f:
            writer = csv.writer(f, lineterminator="\n")
            for col, col_type in columns.items():
                writer.writerow([table, col, col_type.__name__])

    def table(self, table: str) -> Query:
        tables = self._load_structure()
        path = self._path(table, tables)
        return Query(self, table, path, dict(tables[table]))
