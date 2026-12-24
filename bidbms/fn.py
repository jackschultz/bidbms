"""The functions a query can use, as in aggregate(total=fn.sum("pages"))."""

from .aggregates import (
    Accumulator,
    Aggregate,
    Avg,
    Count,
    CountDistinct,
    CountRows,
    Max,
    Min,
    Sum,
)

__all__ = ["avg", "count", "count_distinct", "max", "min", "sum"]


def count(column: str = "*") -> Aggregate:
    """How many rows, or how many values of a column that aren't NULL."""
    return Aggregate(CountRows, "*") if column == "*" else _reads(Count, column)


def count_distinct(column: str) -> Aggregate:
    """How many different values a column has, leaving out NULL."""
    return _reads(CountDistinct, column)


def sum(column: str) -> Aggregate:
    return _reads(Sum, column)


def avg(column: str) -> Aggregate:
    return _reads(Avg, column)


def min(column: str) -> Aggregate:
    return _reads(Min, column)


def max(column: str) -> Aggregate:
    return _reads(Max, column)


def _reads(function: type[Accumulator], column: str) -> Aggregate:
    if not isinstance(column, str):
        raise TypeError(f"fn.{function.name}() takes a column's name, not {column!r}")
    if column == "*":
        raise ValueError(f"fn.{function.name}() needs a column's name, not '*'")
    return Aggregate(function, column)
