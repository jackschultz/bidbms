"""Aggregate functions: COUNT, COUNT(DISTINCT), SUM, AVG, MIN and MAX.

Each function is an accumulator class. The HashAggregate plan node makes one
accumulator per aggregate for each group, calls step() with the value each
row of the group holds, then calls finalize() once for the group's answer.
Python's sqlite3 module names the two methods the same way for a
user-defined aggregate; PostgreSQL calls them the state transition function
and the final function.

Every function except COUNT(*) skips NULL: a NULL is an unknown value, not a
zero, so it adds nothing to a sum and is not one of the values averaged.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from decimal import (
    ROUND_DOWN,
    ROUND_HALF_UP,
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    localcontext,
)
from typing import Any, ClassVar

from .types import TYPES, CellValue, ColumnDef, ColumnType

Number = int | float | Decimal
# (function name, column name, the column's type) -> the answer's type
TypeRule = Callable[[str, str, ColumnType], ColumnType]

# Python rounds a decimal sum to the precision the running program has set, 28
# digits unless it says otherwise. A stored decimal has at most 29 digits
# before its point and 28 after, so with 100 no sum of them is ever rounded.
EXACT = Context(
    prec=100,
    rounding=ROUND_HALF_UP,
    traps=[DivisionByZero, InvalidOperation, Overflow],
)


def _count_type(func: str, column: str, input_type: ColumnType) -> ColumnType:
    """A count is an int whatever it counts."""
    return TYPES["int"]


def _sum_type(func: str, column: str, input_type: ColumnType) -> ColumnType:
    """SUM and AVG of a float column are float. Of an int or decimal column
    they are decimal, as PostgreSQL answers numeric for bigint and numeric:
    a sum of 64-bit ints can outgrow 64 bits, and an average is a fraction."""
    if input_type.name == "float":
        return input_type
    if input_type.name in ("int", "decimal"):
        return TYPES["decimal"]
    raise TypeError(
        f"{func}() requires a numeric column (int, float, or decimal): "
        f"{column} is {input_type.name}"
    )


def _ordered_type(func: str, column: str, input_type: ColumnType) -> ColumnType:
    """MIN and MAX answer with the column's own type. A bool column has no
    MIN or MAX in PostgreSQL, which has bool_and and bool_or instead."""
    if input_type.name == "bool":
        raise TypeError(f"{func}() does not support bool column: {column}")
    return input_type


def _add(total: Any, value: Any) -> Number:
    """total + value, with every digit kept when they are decimals."""
    answer: Number = (
        EXACT.add(total, value) if isinstance(value, Decimal) else total + value
    )
    return answer


def _check_range(func: str, total: Number) -> None:
    """Refuse a float total past the largest float, as PostgreSQL does. It
    became infinity on the way, which a float column does not hold either."""
    if isinstance(total, float) and not math.isfinite(total):
        raise ValueError(f"{func}() is out of range for a float")


class Accumulator:
    """The running state of one aggregate function for one group."""

    name: ClassVar[str]  # as it is in fn
    sql_format: ClassVar[str]  # the function in SQL, with {} for its column
    # raises TypeError for a type it can't read
    output_type: ClassVar[staticmethod[[str, str, ColumnType], ColumnType]]
    nullable: ClassVar[bool] = True  # NULL for a group with no non-NULL values

    def step(self, value: CellValue | None) -> None:
        raise NotImplementedError

    def finalize(self) -> CellValue | None:
        raise NotImplementedError


class CountRows(Accumulator):
    """COUNT(*): every row in the group, whatever its columns hold."""

    name = "count"
    sql_format = "COUNT({})"
    output_type = staticmethod(_count_type)
    nullable = False

    def __init__(self) -> None:
        self.count = 0

    def step(self, value: CellValue | None) -> None:
        self.count += 1

    def finalize(self) -> int:
        return self.count


class Count(Accumulator):
    """COUNT(column): the rows whose value is not NULL."""

    name = "count"
    sql_format = "COUNT({})"
    output_type = staticmethod(_count_type)
    nullable = False

    def __init__(self) -> None:
        self.count = 0

    def step(self, value: CellValue | None) -> None:
        if value is not None:
            self.count += 1

    def finalize(self) -> int:
        return self.count


class CountDistinct(Accumulator):
    """COUNT(DISTINCT column): how many different non-NULL values."""

    name = "count_distinct"
    sql_format = "COUNT(DISTINCT {})"
    output_type = staticmethod(_count_type)
    nullable = False

    def __init__(self) -> None:
        self.seen: set[CellValue] = set()

    def step(self, value: CellValue | None) -> None:
        if value is not None:
            self.seen.add(value)

    def finalize(self) -> int:
        return len(self.seen)


class Sum(Accumulator):
    """SUM(column): the total of the non-NULL values."""

    name = "sum"
    sql_format = "SUM({})"
    output_type = staticmethod(_sum_type)

    def __init__(self) -> None:
        self.total: Number | None = None

    def step(self, value: Any) -> None:
        if value is not None:
            self.total = value if self.total is None else _add(self.total, value)

    def finalize(self) -> Number | None:
        if self.total is None:
            return None
        _check_range("sum", self.total)
        return Decimal(self.total) if isinstance(self.total, int) else self.total


class Avg(Accumulator):
    """AVG(column): the total of the non-NULL values over how many there are.
    A decimal average is rounded the way PostgreSQL rounds numeric division."""

    name = "avg"
    sql_format = "AVG({})"
    output_type = staticmethod(_sum_type)

    def __init__(self) -> None:
        self.total: Number = 0
        self.count = 0

    def step(self, value: Any) -> None:
        if value is not None:
            self.total = _add(self.total, value)
            self.count += 1

    def finalize(self) -> Number | None:
        if self.count == 0:
            return None
        _check_range("avg", self.total)
        if isinstance(self.total, float):
            return self.total / self.count
        return divide_numeric(Decimal(self.total), Decimal(self.count))


class Min(Accumulator):
    """MIN(column): the smallest non-NULL value."""

    name = "min"
    sql_format = "MIN({})"
    output_type = staticmethod(_ordered_type)

    def __init__(self) -> None:
        self.smallest: Any = None

    def step(self, value: Any) -> None:
        if value is not None and (self.smallest is None or value < self.smallest):
            self.smallest = value

    def finalize(self) -> CellValue | None:
        smallest: CellValue | None = self.smallest
        return smallest


class Max(Accumulator):
    """MAX(column): the largest non-NULL value."""

    name = "max"
    sql_format = "MAX({})"
    output_type = staticmethod(_ordered_type)

    def __init__(self) -> None:
        self.largest: Any = None

    def step(self, value: Any) -> None:
        if value is not None and (self.largest is None or value > self.largest):
            self.largest = value

    def finalize(self) -> CellValue | None:
        largest: CellValue | None = self.largest
        return largest


@dataclass(frozen=True)
class Aggregate:
    """A function and the column it reads, as fn.sum("pages") gives.
    COUNT(*) reads column "*"."""

    function: type[Accumulator]
    column: str

    def __repr__(self) -> str:
        return f"fn.{self.function.name}({self.column!r})"

    def sql(self) -> str:
        """The aggregate in SQL, e.g. COUNT(DISTINCT books.id)."""
        return self.function.sql_format.format(self.column)

    def output_column(self, columns: dict[str, ColumnDef]) -> ColumnDef:
        """The column it answers with, given the columns it reads from."""
        if self.column == "*":  # COUNT(*) reads no column
            out_type = TYPES["int"]
        else:
            in_type = columns[self.column].col_type
            out_type = self.function.output_type(
                self.function.name, self.column, in_type
            )
        return ColumnDef(out_type, nullable=self.function.nullable)


# Each aggregate in a query, after the name it was given.
NamedAggregates = tuple[tuple[str, Aggregate], ...]


# PostgreSQL keeps a numeric as base-10000 digits and picks the scale of a
# division's answer from them: at least 16 significant digits, so that
# numeric is no less accurate than a float, and never fewer decimals than
# either input has (select_div_scale in src/backend/utils/adt/numeric.c).
MIN_SIGNIFICANT_DIGITS = 16
DIGITS_PER_BASE_10000_DIGIT = 4
MAX_DISPLAY_SCALE = 1000


def _base_10000_weight_and_first_digit(value: Decimal) -> tuple[int, int]:
    """Which base-10000 place a value's first digit is in, and that digit."""
    if value == 0:
        return 0, 0
    magnitude = abs(value)
    weight = magnitude.adjusted() // DIGITS_PER_BASE_10000_DIGIT
    first = int(magnitude.scaleb(-DIGITS_PER_BASE_10000_DIGIT * weight))
    return weight, first


def _scale(value: Decimal) -> int:
    """How many digits it has after the decimal point."""
    exponent = value.as_tuple().exponent
    assert isinstance(exponent, int)
    return max(0, -exponent)


def divide_numeric(dividend: Decimal, divisor: Decimal) -> Decimal:
    """dividend / divisor, rounded half away from zero to the scale
    PostgreSQL gives a numeric division: 5.00 / 3 is 1.6666666666666667."""
    with localcontext(EXACT) as ctx:
        weight1, first1 = _base_10000_weight_and_first_digit(dividend)
        weight2, first2 = _base_10000_weight_and_first_digit(divisor)
        quotient_weight = weight1 - weight2 - (1 if first1 <= first2 else 0)
        scale = max(
            MIN_SIGNIFICANT_DIGITS - quotient_weight * DIGITS_PER_BASE_10000_DIGIT,
            _scale(dividend),
            _scale(divisor),
            0,
        )
        scale = min(scale, MAX_DISPLAY_SCALE)
        # Every digit the answer keeps and one more, cut off there rather
        # than rounded, so the one rounding below is exact.
        ctx.prec = max(dividend.adjusted() - divisor.adjusted(), 0) + scale + 3
        ctx.rounding = ROUND_DOWN
        quotient = dividend / divisor
        return quotient.quantize(Decimal(1).scaleb(-scale), rounding=ROUND_HALF_UP)
