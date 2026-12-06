"""A minimal CSV-backed database engine with a structure table."""

from __future__ import annotations

import csv
import keyword
import os
import re
import shutil
import tempfile
from collections.abc import Callable, Iterable, Iterator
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


def _validate_name(kind: str, name: str) -> None:
    if not NAME.fullmatch(name) or keyword.iskeyword(name):
        raise ValueError(f"Bad {kind} name: {name}")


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

    def _require_mutable(self, table: str) -> None:
        if table == STRUCTURE:
            raise ValueError("Cannot modify _structure directly")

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

    def insert(
        self, table: str, /, **values: str | int
    ) -> dict[str, str | int]:
        self._require_mutable(table)
        tables = self._load_structure()
        path = self._path(table, tables)
        columns = tables[table]
        ordered = self._prepare_row(columns, values)
        with open(path, "a", newline="", encoding="utf-8") as f:
            writer = csv.writer(f, lineterminator="\n")
            writer.writerow(ordered)
        return dict(zip(columns, ordered))

    def insert_many(
        self, table: str, rows: Iterable[dict[str, str | int]]
    ) -> int:
        self._require_mutable(table)
        if isinstance(rows, (str, bytes, dict)):
            raise TypeError("rows must be an iterable of row dicts")
        tables = self._load_structure()
        path = self._path(table, tables)
        columns = tables[table]
        prepared: list[list[str | int]] = []
        for raw in rows:
            if not isinstance(raw, dict):
                raise TypeError("Each row must be a dict")
            prepared.append(self._prepare_row(columns, raw))
        if not prepared:
            return 0
        with open(path, "a", newline="", encoding="utf-8") as f:
            writer = csv.writer(f, lineterminator="\n")
            writer.writerows(prepared)
        return len(prepared)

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

    def update(
        self,
        table: str,
        *,
        where: dict[str, str | int],
        values: dict[str, str | int],
    ) -> int:
        self._require_mutable(table)
        if not isinstance(where, dict):
            raise TypeError("where must be a dict")
        if not isinstance(values, dict):
            raise TypeError("values must be a dict")
        if not where:
            raise ValueError(
                "update() requires a non-empty where dict; "
                "use update_all() to update every row"
            )
        if not values:
            raise ValueError("update() requires at least one column value")
        tables = self._load_structure()
        path = self._path(table, tables)
        columns = tables[table]
        self._validate(columns, where)
        self._validate(columns, values)
        return self._rewrite(
            table,
            path,
            columns,
            lambda row: all(row[c] == v for c, v in where.items()),
            values,
        )

    def update_all(
        self, table: str, /, **values: str | int
    ) -> int:
        self._require_mutable(table)
        if not values:
            raise ValueError(
                "update_all() requires at least one column value"
            )
        tables = self._load_structure()
        path = self._path(table, tables)
        columns = tables[table]
        self._validate(columns, values)
        return self._rewrite(
            table, path, columns, lambda _row: True, values
        )

    def delete(
        self, table: str, /, **filters: str | int
    ) -> int:
        self._require_mutable(table)
        if not filters:
            raise ValueError(
                "delete() requires at least one filter; "
                "use delete_all() to delete every row"
            )
        tables = self._load_structure()
        path = self._path(table, tables)
        columns = tables[table]
        self._validate(columns, filters)
        return self._rewrite(
            table,
            path,
            columns,
            lambda row: all(row[c] == v for c, v in filters.items()),
            None,
        )

    def delete_all(self, table: str) -> int:
        self._require_mutable(table)
        tables = self._load_structure()
        path = self._path(table, tables)
        columns = tables[table]
        return self._rewrite(table, path, columns, lambda _row: True, None)
