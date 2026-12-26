"""The conditions that where() and having() test each row against."""

from __future__ import annotations

import functools
import operator
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any

from .types import (
    TYPES,
    CellValue,
    ColumnDef,
    ColumnType,
    Row,
    unknown_column,
    validate_value,
)

TriBool = bool | None

SET_OPERATORS = frozenset({"in", "not in"})
CONTAINS_OPERATORS = {"contains": "LIKE", "icontains": "ILIKE"}  # and their SQL
TEXT_OPERATORS = frozenset({"like", "ilike", *CONTAINS_OPERATORS})
NULL_OPERATORS = frozenset({"is", "is not"})
DISTINCT_OPERATORS = frozenset({"is distinct from", "is not distinct from"})


class QueryValue:
    """A query, which a condition can take in place of a value or a list."""


@dataclass(frozen=True)
class Col:
    """A column on the right side of a condition, read from the same row."""

    name: str


def col(name: str) -> Col:
    """Compare with another column, as in where("pages_read", "<", col("pages"))."""
    if not isinstance(name, str):
        raise TypeError(f"col() takes a column's name, not {name!r}")
    return Col(name)


@dataclass(frozen=True)
class AnyOf:
    """Matches a row when at least one of its conditions does."""

    conditions: tuple[Condition, ...]


@dataclass(frozen=True)
class AllOf:
    """Matches a row when every one of its conditions does."""

    conditions: tuple[Condition, ...]


# One (column, operator, value) tuple, or a group of conditions.
Condition = tuple[str, str, Any] | AnyOf | AllOf


def any_of(*conditions: Condition) -> AnyOf:
    """At least one of these must match: (column, operator, value) tuples,
    or further any_of() and all_of() groups."""
    return AnyOf(_members("any_of", conditions))


def all_of(*conditions: Condition) -> AllOf:
    """Every one of these must match, for a group inside any_of()."""
    return AllOf(_members("all_of", conditions))


def _members(name: str, conditions: tuple[Condition, ...]) -> tuple[Condition, ...]:
    if not conditions:
        raise ValueError(f"{name}() needs at least one condition")
    members: list[Condition] = []
    for condition in conditions:
        if isinstance(condition, (AnyOf, AllOf)):
            members.append(condition)
        elif isinstance(condition, tuple) and len(condition) == 3:
            column, op, value = condition
            members.append((column, op, _frozen(value)))
        else:
            raise TypeError(
                f"{name}() takes (column, operator, value) tuples, such as "
                f'("title", "=", "Kafka"), not {condition!r}'
            )
    return tuple(members)


def _frozen(value: Any) -> Any:
    """A list or set as a tuple, so a query can't change after it is built."""
    return tuple(value) if isinstance(value, (list, set, frozenset)) else value


def one_condition(method: str, arguments: tuple[Any, ...]) -> Condition:
    """What where() or having() was given, as one condition."""
    match arguments:
        case [AnyOf() | AllOf() as group]:
            return group
        case [column, op, value] if not isinstance(column, (AnyOf, AllOf)):
            return (column, op, _frozen(value))
    raise TypeError(
        f"{method}() takes a column, an operator and a value, "
        f"or one any_of(...) or all_of(...)"
    )


def each_condition(conditions: tuple[Condition, ...]) -> Iterator[tuple[str, str, Any]]:
    """Every (column, operator, value), those inside groups too."""
    for item in conditions:
        if isinstance(item, (AnyOf, AllOf)):
            yield from each_condition(item.conditions)
        else:
            yield item


def condition_columns(conditions: tuple[Condition, ...]) -> Iterator[str]:
    """Every column the conditions name, on either side."""
    for column, _, value in each_condition(conditions):
        yield column
        if isinstance(value, Col):
            yield value.name


def map_conditions(
    conditions: tuple[Condition, ...],
    change: Callable[[str, str, Any], tuple[str, str, Any]],
) -> tuple[Condition, ...]:
    """The same groups, with each (column, operator, value) in them changed."""
    return tuple(
        replace(item, conditions=map_conditions(item.conditions, change))
        if isinstance(item, (AnyOf, AllOf))
        else change(*item)
        for item in conditions
    )


@functools.lru_cache(maxsize=256)
def _compile_like(pattern: str, ignore_case: bool) -> re.Pattern[str]:
    """Translate SQL LIKE wildcards (% and _) into a compiled regex."""
    first, *rest = (
        "".join("." if ch == "_" else re.escape(ch) for ch in part)
        for part in pattern.split("%")
    )
    regex = first
    if rest:
        *middle, last = rest
        # (?>...) keeps the first fit, or many % would try every split of the text.
        regex += "".join(f"(?>.*?{part})" for part in middle) + ".*" + last
    flags = re.DOTALL | (re.IGNORECASE if ignore_case else 0)
    return re.compile(regex, flags)


@functools.lru_cache(maxsize=256)
def _compile_text(text: str) -> re.Pattern[str]:
    """Find this text as typed, ignoring case the way ilike does."""
    return re.compile(re.escape(text), re.IGNORECASE)


def _op_in(cell: CellValue, values: frozenset[CellValue]) -> bool:
    return cell in values


def _op_not_in(cell: CellValue, values: frozenset[CellValue]) -> bool:
    return cell not in values


def _op_like(cell: str, pattern: str) -> bool:
    return _compile_like(pattern, False).fullmatch(cell) is not None


def _op_ilike(cell: str, pattern: str) -> bool:
    return _compile_like(pattern, True).fullmatch(cell) is not None


def _op_contains(cell: str, text: str) -> bool:
    return text in cell


def _op_icontains(cell: str, text: str) -> bool:
    return _compile_text(text).search(cell) is not None


def _op_is(cell: CellValue | None, _val: None) -> bool:
    return cell is None


def _op_is_not(cell: CellValue | None, _val: None) -> bool:
    return cell is not None


def _op_is_distinct_from(cell: CellValue | None, val: CellValue | None) -> bool:
    if val is None:
        return cell is not None
    if cell is None:
        return True
    return cell != val


def _op_is_not_distinct_from(
    cell: CellValue | None, val: CellValue | None
) -> bool:
    return not _op_is_distinct_from(cell, val)


def _nullable_cmp(
    fn: Callable[[Any, Any], bool],
) -> Callable[[Any, Any], TriBool]:
    def _eval(cell: Any, val: Any) -> TriBool:
        if cell is None:
            return None
        return fn(cell, val)

    return _eval


def _op_in_nullable(
    cell: CellValue | None, values: frozenset[CellValue]
) -> TriBool:
    if not values:
        return False
    if cell is None:
        return None
    return cell in values


def _op_not_in_nullable(
    cell: CellValue | None, values: frozenset[CellValue]
) -> TriBool:
    if not values:
        return True
    if cell is None:
        return None
    return cell not in values


OPERATORS: dict[str, Callable[[Any, Any], TriBool]] = {
    "=": operator.eq,
    "!=": operator.ne,
    "<": operator.lt,
    "<=": operator.le,
    ">": operator.gt,
    ">=": operator.ge,
    "in": _op_in,
    "not in": _op_not_in,
    "like": _op_like,
    "ilike": _op_ilike,
    "contains": _op_contains,
    "icontains": _op_icontains,
    "is": _op_is,
    "is not": _op_is_not,
    "is distinct from": _op_is_distinct_from,
    "is not distinct from": _op_is_not_distinct_from,
}

NULLABLE_OPERATORS: dict[str, Callable[[Any, Any], TriBool]] = {
    "=": _nullable_cmp(operator.eq),
    "!=": _nullable_cmp(operator.ne),
    "<": _nullable_cmp(operator.lt),
    "<=": _nullable_cmp(operator.le),
    ">": _nullable_cmp(operator.gt),
    ">=": _nullable_cmp(operator.ge),
    "in": _op_in_nullable,
    "not in": _op_not_in_nullable,
    "like": _nullable_cmp(_op_like),
    "ilike": _nullable_cmp(_op_ilike),
    "contains": _nullable_cmp(_op_contains),
    "icontains": _nullable_cmp(_op_icontains),
    "is": _op_is,
    "is not": _op_is_not,
    "is distinct from": _op_is_distinct_from,
    "is not distinct from": _op_is_not_distinct_from,
}


def _check_shape(column: Any, op: Any, value: Any) -> str:
    """The operator in lower case, once the condition makes sense."""
    if not isinstance(op, str):
        raise TypeError("Operator must be str")
    low = op.lower()
    if low not in OPERATORS:
        supported = ", ".join(repr(k) for k in OPERATORS)
        raise ValueError(f"Unsupported operator: {op!r} (supported: {supported})")
    if isinstance(column, Col):
        raise TypeError(f"The left side is the column's name alone: {column.name!r}")
    if not isinstance(column, str):
        raise TypeError("Column name must be str")
    if low in NULL_OPERATORS:
        if value is not None:
            raise ValueError(f"{low!r} only accepts None (got {value!r})")
    elif low in SET_OPERATORS and not isinstance(value, QueryValue):
        if not isinstance(value, tuple):
            raise TypeError(f"{low!r} requires a list, tuple, set, or query")
        if None in value:
            raise ValueError(f"{low!r} cannot contain None; use 'is' or 'is not'")
    elif value is None and low not in DISTINCT_OPERATORS:
        raise ValueError(f"{low!r} cannot compare with None; use 'is' or 'is not'")
    elif low in TEXT_OPERATORS and not isinstance(value, str):
        kinds = {Col: "a column", QueryValue: "a query"}
        given = next((v for k, v in kinds.items() if isinstance(value, k)), repr(value))
        raise TypeError(f"{low!r} on {column} takes text (str), not {given}")
    return low


def comparable(one: str, other: str) -> bool:
    """Whether two types compare: only with themselves, but for int and decimal."""
    return one == other or {one, other} == {"int", "decimal"}


def _check_value(column: str, value: Any, columns: dict[str, ColumnDef]) -> Any:
    """The value as the column's own type holds it, or as a type beside it."""
    col_type = columns[column].col_type
    if isinstance(value, str) and value in columns and col_type.name != "text":
        raise TypeError(
            f"{column} is {col_type.name} and {value!r} is text; to compare with "
            f"that column, write col({value!r})"
        )
    if type(value) is int and col_type.name == "decimal":
        validate_value(column, TYPES["int"], value)
        return Decimal(value)
    if type(value) is Decimal and col_type.name == "int":
        return validate_value(column, TYPES["decimal"], value)
    return validate_value(column, col_type, value)


def _check_col(column: str, other: str, columns: dict[str, ColumnDef]) -> None:
    if other not in columns:
        raise unknown_column(other, columns)
    ours, theirs = (columns[name].col_type.name for name in (column, other))
    if not comparable(ours, theirs):
        raise TypeError(f"{column} is {ours} and {other} is {theirs}")


def check_shapes(conditions: tuple[Condition, ...]) -> tuple[Condition, ...]:
    """The conditions checked as far as they can be without their table."""

    def check(column: str, op: str, value: Any) -> tuple[str, str, Any]:
        return (column, _check_shape(column, op, value), value)

    return map_conditions(conditions, check)


def check_conditions(
    conditions: tuple[Condition, ...],
    columns: dict[str, ColumnDef],
    plan_query: Callable[[str, str, ColumnType, Any], Any],
) -> tuple[Condition, ...]:
    """The conditions with each operator and value checked and normalized, and
    each query among the values planned."""

    def check(column: str, raw_op: str, value: Any) -> tuple[str, str, Any]:
        op = _check_shape(column, raw_op, value)
        if column not in columns:
            raise unknown_column(column, columns)
        col_type = columns[column].col_type
        if op in TEXT_OPERATORS and col_type.name != "text":
            raise TypeError(f"{op!r} requires a text column: {column}")
        if isinstance(value, QueryValue):
            value = plan_query(column, op, col_type, value)
        elif isinstance(value, Col):
            _check_col(column, value.name, columns)
        elif op in SET_OPERATORS:
            value = tuple(_check_value(column, each, columns) for each in value)
        elif value is not None:
            value = _check_value(column, value, columns)
        return (column, op, value)

    return map_conditions(conditions, check)


def matcher(
    conditions: tuple[Condition, ...], columns: dict[str, ColumnDef]
) -> Callable[[Row], bool]:
    """A function that says whether a row meets every checked condition."""
    tests = [_test(item, columns) for item in conditions]
    if len(tests) == 1:
        return tests[0]
    return lambda row: all(test(row) for test in tests)


def _test(item: Condition, columns: dict[str, ColumnDef]) -> Callable[[Row], bool]:
    if isinstance(item, AllOf):
        return matcher(item.conditions, columns)
    if isinstance(item, AnyOf):
        tests = [_test(member, columns) for member in item.conditions]
        return lambda row: any(test(row) for test in tests)
    column, op, value = item
    if isinstance(value, Col):
        return _test_columns(column, op, value.name)
    if value is None and op not in NULL_OPERATORS | DISTINCT_OPERATORS:
        return lambda _row: False  # a query answered NULL, which equals nothing
    compare = (NULLABLE_OPERATORS if columns[column].nullable else OPERATORS)[op]
    wanted = frozenset(value) if isinstance(value, tuple) else value
    # With no NOT to turn it around, an unknown answer is as good as a no.
    return lambda row: compare(row[column], wanted) is True


def _test_columns(column: str, op: str, other: str) -> Callable[[Row], bool]:
    compare = OPERATORS[op]
    if op in DISTINCT_OPERATORS:
        return lambda row: compare(row[column], row[other]) is True

    def test(row: Row) -> bool:
        one, two = row[column], row[other]
        return one is not None and two is not None and compare(one, two) is True

    return test


def format_conditions(
    conditions: tuple[Condition, ...],
    show: Callable[[Any], str],
    names: dict[str, str] | None = None,
) -> str:
    """Checked conditions as SQL, with show() writing each value and names
    giving the expression behind a column's name."""
    return " AND ".join(_format(item, show, names or {}) for item in conditions)


def _format(item: Condition, show: Callable[[Any], str], names: dict[str, str]) -> str:
    if isinstance(item, (AnyOf, AllOf)):
        word = " OR " if isinstance(item, AnyOf) else " AND "
        members = (_format(member, show, names) for member in item.conditions)
        return f"({word.join(members)})"
    column, op, value = item
    name = names.get(column, column)
    if isinstance(value, Col):
        return f"{name} {op.upper()} {names.get(value.name, value.name)}"
    if op in NULL_OPERATORS:
        return f"{name} {op.upper()} NULL"
    if op in SET_OPERATORS and isinstance(value, tuple):
        if not value:
            return "1 = 0" if op == "in" else "1 = 1"
        return f"{name} {op.upper()} ({', '.join(show(each) for each in value)})"
    if op in CONTAINS_OPERATORS:
        escaped = re.sub(r"([\\%_])", r"\\\1", value)
        return f"{name} {CONTAINS_OPERATORS[op]} {show(f'%{escaped}%')} ESCAPE '\\'"
    return f"{name} {op.upper()} {show(value)}"
