"""Strict scalar column types and CSV encoding for bidbms."""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

CellValue = int | str | bool | float | Decimal | date | datetime

# Signed 64-bit integer bounds (matching Act 2 Rust i64).
INT64_MIN = -(1 << 63)
INT64_MAX = (1 << 63) - 1

# Fixed 16-byte binary decimal bounds (96-bit unsigned mantissa + scale 0..28,
# matching rust_decimal::Decimal byte-for-byte in Act 2).
MAX_DECIMAL_MANTISSA = (1 << 96) - 1
MAX_DECIMAL_SCALE = 28

_INT_CSV = re.compile(r"-?[0-9]+")
_DATE_CSV = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


@dataclass(frozen=True)
class ColumnType:
    """Contract between the bidbms public API and CSV storage encoding."""

    name: str
    python_type: type
    validate: Callable[[object], Any]
    to_csv: Callable[[Any], str]
    from_csv: Callable[[str], Any]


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
        raise TypeError(f"{col} {exc}") from exc
    except ValueError as exc:
        raise ValueError(f"{col}: {exc}") from exc
