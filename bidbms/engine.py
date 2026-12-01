"""A minimal CSV-backed database engine with a structure table."""

from __future__ import annotations

import csv
import re
from collections.abc import Iterator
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

    def create_table(
        self, table: str, columns: dict[str, type]
    ) -> None:
        if not NAME.fullmatch(table):
            raise ValueError(f"Bad table name: {table}")
        if not columns:
            raise ValueError("A table needs at least one column")
        for col, col_type in columns.items():
            if not NAME.fullmatch(col):
                raise ValueError(f"Bad column name: {col}")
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

    def insert(
        self, table: str, /, **values: str | int
    ) -> dict[str, str | int]:
        if table == STRUCTURE:
            raise ValueError("Use create_table to add a table")
        tables = self._load_structure()
        path = self._path(table, tables)
        columns = tables[table]
        self._validate(columns, values)
        missing = [c for c in columns if c not in values]
        if missing:
            raise ValueError(f"Missing columns: {missing}")
        row = {col: values[col] for col in columns}
        with open(path, "a", newline="", encoding="utf-8") as f:
            writer = csv.writer(f, lineterminator="\n")
            writer.writerow(row.values())
        return row

    def find_by(
        self, table: str, /, **filters: str | int
    ) -> list[dict[str, str | int]]:
        tables = self._load_structure()
        path = self._path(table, tables)
        columns = tables[table]
        self._validate(columns, filters)
        return [
            row
            for row in self._scan(path, columns)
            if all(row[c] == v for c, v in filters.items())
        ]
