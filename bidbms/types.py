"""Strict scalar column types and CSV encoding for bidbms."""

from __future__ import annotations

import csv
import math
import os
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import IO, Any


class IntegrityError(ValueError):
    """Raised when a write violates a primary key, unique, NOT NULL, or
    foreign key constraint."""


CellValue = int | str | bool | float | Decimal | date | datetime
Row = dict[str, CellValue | None]

# Signed 64-bit integer bounds.
INT64_MIN = -(1 << 63)
INT64_MAX = (1 << 63) - 1

# 96 bits of digits and a scale of 0 to 28, as in Rust's rust_decimal.
MAX_DECIMAL_MANTISSA = (1 << 96) - 1
MAX_DECIMAL_SCALE = 28

_INT_CSV = re.compile(r"-?[0-9]+")
_DATE_CSV = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


@dataclass(frozen=True)
class ColumnType:
    """Contract between the bidbms public API and CSV storage encoding."""

    name: str
    python_type: type
    validate: Callable[[object], CellValue]
    to_csv: Callable[[Any], str]
    from_csv: Callable[[str], CellValue]


def _validate_int(val: object) -> int:
    if type(val) is not int:
        raise TypeError("must be int (bool is not accepted)")
    if val < INT64_MIN or val > INT64_MAX:
        raise ValueError(
            f"int out of 64-bit signed range ({INT64_MIN}..{INT64_MAX}): {val}"
        )
    return val


def _int_to_csv(val: int) -> str:
    return str(_validate_int(val))


def _int_from_csv(raw: str) -> int:
    if _INT_CSV.fullmatch(raw) is None:
        raise ValueError(f"Invalid int: {raw!r}")
    return _validate_int(int(raw))


def _validate_text(val: object) -> str:
    if type(val) is not str:
        raise TypeError("must be text (str)")
    return val


def _text_to_csv(val: str) -> str:
    return _validate_text(val)


def _text_from_csv(raw: str) -> str:
    return raw


def _validate_bool(val: object) -> bool:
    if type(val) is not bool:
        raise TypeError("must be bool (True or False)")
    return val


def _bool_to_csv(val: bool) -> str:
    return "true" if _validate_bool(val) else "false"


def _bool_from_csv(raw: str) -> bool:
    if raw == "true":
        return True
    if raw == "false":
        return False
    raise ValueError(f"Invalid bool: {raw!r} (expected 'true' or 'false')")


def _validate_float(val: object) -> float:
    if type(val) is not float:
        raise TypeError("must be float")
    if not math.isfinite(val):
        raise ValueError(f"float cannot be NaN or Infinity: {val!r}")
    return 0.0 if val == 0.0 else val


def _float_to_csv(val: float) -> str:
    return repr(_validate_float(val))


def _float_from_csv(raw: str) -> float:
    if not raw or raw != raw.strip() or "_" in raw:
        raise ValueError(f"Invalid float: {raw!r}")
    try:
        parsed = float(raw)
    except ValueError as exc:
        raise ValueError(f"Invalid float: {raw!r}") from exc
    return _validate_float(parsed)


def _validate_decimal(val: object) -> Decimal:
    if type(val) is not Decimal:
        raise TypeError("must be decimal (Decimal, not float or int)")
    if not val.is_finite():
        raise ValueError(f"decimal cannot be NaN or Infinity: {val!r}")
    parts = val.as_tuple()
    exponent = parts.exponent
    assert isinstance(exponent, int)
    if exponent > 0:
        if all(d == 0 for d in parts.digits):
            return Decimal(0)
        if len(parts.digits) + exponent > 29:
            raise ValueError(f"decimal out of 16-byte range: {val}")
        unscaled = int("".join(str(d) for d in parts.digits)) * (10**exponent)
        scale = 0
        normalized = Decimal(-unscaled if parts.sign else unscaled)
    else:
        unscaled = int("".join(str(d) for d in parts.digits))
        scale = -exponent
        normalized = (
            Decimal((0, parts.digits, exponent)) if unscaled == 0 else val
        )
    if scale > MAX_DECIMAL_SCALE or unscaled > MAX_DECIMAL_MANTISSA:
        raise ValueError(
            f"decimal out of 16-byte range (max 28 digits/scale): {val}"
        )
    return normalized


def _decimal_to_csv(val: Decimal) -> str:
    return format(_validate_decimal(val), "f")


def _decimal_from_csv(raw: str) -> Decimal:
    if not raw or raw != raw.strip() or "_" in raw:
        raise ValueError(f"Invalid decimal: {raw!r}")
    try:
        parsed = Decimal(raw)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid decimal: {raw!r}") from exc
    return _validate_decimal(parsed)


def _validate_date(val: object) -> date:
    if type(val) is not date:
        raise TypeError("must be date (datetime is not accepted)")
    return val


def _date_to_csv(val: date) -> str:
    return _validate_date(val).isoformat()


def _date_from_csv(raw: str) -> date:
    if _DATE_CSV.fullmatch(raw) is None:
        raise ValueError(f"Invalid date: {raw!r} (expected YYYY-MM-DD)")
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(f"Invalid date: {raw!r}") from exc


def _validate_instant(val: object) -> datetime:
    if type(val) is not datetime:
        raise TypeError("must be instant (timezone-aware datetime)")
    if val.tzinfo is None or val.utcoffset() is None:
        raise ValueError(
            "instant requires a timezone-aware datetime (naive datetime rejected)"
        )
    return val.astimezone(UTC)


def _instant_to_csv(val: datetime) -> str:
    utc = _validate_instant(val)
    return utc.isoformat().replace("+00:00", "Z")


def _instant_from_csv(raw: str) -> datetime:
    if "T" not in raw and "t" not in raw:
        raise ValueError(
            f"Invalid instant: {raw!r} (expected ISO-8601 UTC timestamp)"
        )
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(f"Invalid instant: {raw!r}") from exc
    return _validate_instant(parsed)


INT_TYPE = ColumnType(
    name="int",
    python_type=int,
    validate=_validate_int,
    to_csv=_int_to_csv,
    from_csv=_int_from_csv,
)
TEXT_TYPE = ColumnType(
    name="text",
    python_type=str,
    validate=_validate_text,
    to_csv=_text_to_csv,
    from_csv=_text_from_csv,
)
BOOL_TYPE = ColumnType(
    name="bool",
    python_type=bool,
    validate=_validate_bool,
    to_csv=_bool_to_csv,
    from_csv=_bool_from_csv,
)
FLOAT_TYPE = ColumnType(
    name="float",
    python_type=float,
    validate=_validate_float,
    to_csv=_float_to_csv,
    from_csv=_float_from_csv,
)
DECIMAL_TYPE = ColumnType(
    name="decimal",
    python_type=Decimal,
    validate=_validate_decimal,
    to_csv=_decimal_to_csv,
    from_csv=_decimal_from_csv,
)
DATE_TYPE = ColumnType(
    name="date",
    python_type=date,
    validate=_validate_date,
    to_csv=_date_to_csv,
    from_csv=_date_from_csv,
)
INSTANT_TYPE = ColumnType(
    name="instant",
    python_type=datetime,
    validate=_validate_instant,
    to_csv=_instant_to_csv,
    from_csv=_instant_from_csv,
)

TYPES: dict[str, ColumnType] = {
    t.name: t
    for t in (
        INT_TYPE,
        TEXT_TYPE,
        BOOL_TYPE,
        FLOAT_TYPE,
        DECIMAL_TYPE,
        DATE_TYPE,
        INSTANT_TYPE,
    )
}


def resolve_type(name: object, *, col: str | None = None) -> ColumnType:
    """Resolve a canonical type name string into its ColumnType spec."""
    if type(name) is str and name in TYPES:
        return TYPES[name]
    supported = ", ".join(TYPES)
    where = f" for {col}" if col is not None else ""
    raise ValueError(
        f"Unsupported type{where}: {name!r} (supported: {supported})"
    )


def validate_value(col: str, col_type: ColumnType, val: object) -> CellValue:
    """Validate and normalize a column value with column context in errors."""
    try:
        return col_type.validate(val)
    except TypeError as exc:
        raise TypeError(f"{col} {exc}, got {val!r}") from exc
    except ValueError as exc:
        raise ValueError(f"{col}: {exc}") from exc


@dataclass(frozen=True)
class ColumnDef:
    """Resolved per-column schema matching one row of _structure.csv."""

    col_type: ColumnType
    nullable: bool = False
    sequence_default: str | None = None
    has_static_default: bool = False
    static_default: CellValue | None = None


# Python's csv module stops at 131,072 characters unless told otherwise.
MAX_CELL_CHARS = (1 << 31) - 1

_CSV_NEEDS_QUOTE = frozenset({",", '"', "\r", "\n"})


def unknown_column(name: object, columns: Iterable[str]) -> ValueError:
    """The error for a name that isn't a column, listing the ones there are:
    all of them, or only its own table's for a table.column name."""
    known = list(columns)
    table = f"{str(name).partition('.')[0]}."
    listed = [each for each in known if each.startswith(table)] or known
    return ValueError(f"Unknown column: {name} (columns: {', '.join(listed)})")


def format_csv_cell(val: str | None) -> str:
    """Encode one cell as PostgreSQL's COPY ... CSV does: None is empty, empty
    text is "", and only a cell that needs quotes gets them."""
    if val is None:
        return ""
    if val == "":
        return '""'
    if any(ch in _CSV_NEEDS_QUOTE for ch in val):
        return '"' + val.replace('"', '""') + '"'
    return val


def write_csv_row(stream: IO[str], cells: Iterable[str | None]) -> None:
    """Write one CSV row using minimal quoting with unquoted empty cells for NULL."""
    stream.write(",".join(format_csv_cell(c) for c in cells) + "\n")


def append_csv_rows(path: Path, rows: Iterable[Iterable[str | None]]) -> None:
    """Add rows to the end of a table's file, all of them or none: a write that
    stops part way, as when the disk fills, is cut back off."""
    size = path.stat().st_size
    try:
        with open(path, "a", newline="", encoding="utf-8") as f:
            for cells in rows:
                write_csv_row(f, cells)
    except BaseException:
        os.truncate(path, size)
        raise


def _csv_reader(stream: IO[str]) -> Any:
    """Read rows as lists of str, with None for an unquoted empty cell. Its
    line_num is the line of the file the last row read ends on."""
    # one setting for the whole process, so another module may have changed it
    csv.field_size_limit(MAX_CELL_CHARS)
    return csv.reader(stream, quoting=csv.QUOTE_NOTNULL)


def open_csv_rows(
    stream: IO[str],
    path_name: str,
    expected_columns: Iterable[str],
) -> Iterator[list[str | None]]:
    """Check the header now, then read rows one at a time, refusing one of
    another width."""
    expected = list(expected_columns)
    reader = _csv_reader(stream)
    header = next(reader, None)
    if header != expected:
        raise ValueError(
            f"{path_name} header {header} does not match structure {expected}"
        )
    width = len(expected)

    def _rows() -> Iterator[list[str | None]]:
        for raw in reader:
            if len(raw) != width:
                raise ValueError(
                    f"{path_name} line {reader.line_num}: "
                    f"expected {width} columns, got {len(raw)}"
                )
            yield raw

    return _rows()


def read_csv_import(
    stream: IO[str],
    path_name: str,
    columns: dict[str, ColumnDef],
) -> list[dict[str, CellValue | None]]:
    """Read a CSV file into typed rows. Its header may name only some columns,
    and a cell it can't take is reported by file, line and column."""
    reader = _csv_reader(stream)
    header = next(reader, None)
    if not header:
        raise ValueError(f"{path_name}: missing CSV header row")
    seen: set[str] = set()
    specs: list[tuple[str, ColumnDef]] = []
    for raw_col in header:
        if raw_col is None or raw_col not in columns:
            raise unknown_column(raw_col, columns)
        if raw_col in seen:
            raise ValueError(f"Duplicate column in CSV header: {raw_col}")
        seen.add(raw_col)
        specs.append((raw_col, columns[raw_col]))
    width = len(specs)
    rows: list[dict[str, CellValue | None]] = []
    for raw in reader:
        where = f"{path_name} line {reader.line_num}"
        if len(raw) != width:
            raise ValueError(f"{where}: expected {width} columns, got {len(raw)}")
        row: dict[str, CellValue | None] = {}
        for (col, col_def), cell in zip(specs, raw, strict=True):
            if cell is None and not col_def.nullable:
                raise IntegrityError(f"{where}: NOT NULL constraint failed: {col}")
            try:
                row[col] = None if cell is None else col_def.col_type.from_csv(cell)
            except ValueError as exc:
                raise ValueError(f"{where}: {col}: {exc}") from exc
        rows.append(row)
    return rows


def parse_csv_cell(col: str, col_def: ColumnDef, raw: str | None) -> CellValue | None:
    """Parse one CSV cell (from QUOTE_NOTNULL) against its ColumnDef."""
    if raw is None:
        if not col_def.nullable:
            raise ValueError(f"{col}: NULL in non-nullable column")
        return None
    return col_def.col_type.from_csv(raw)


def encode_csv_cell(col_def: ColumnDef, val: CellValue | None) -> str | None:
    """Encode one typed value for write_csv_row (None -> None for empty cell)."""
    if val is None:
        return None
    return col_def.col_type.to_csv(val)
