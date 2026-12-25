"""The conditions that where() and having() test each row against."""

from __future__ import annotations

import functools
import operator
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from typing import Any

from .types import (
    CellValue,
    ColumnDef,
    ColumnType,
    Row,
    unknown_column,
    validate_value,
)

TriBool = bool | None

SET_OPERATORS = frozenset({"in", "not in"})
PATTERN_OPERATORS = frozenset({"like", "ilike"})
NULL_OPERATORS = frozenset({"is", "is not"})
DISTINCT_OPERATORS = frozenset({"is distinct from", "is not distinct from"})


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


def condition_columns(conditions: tuple[Condition, ...]) -> Iterator[str]:
    """Every column the conditions name."""
    for item in conditions:
        if isinstance(item, (AnyOf, AllOf)):
            yield from condition_columns(item.conditions)
        else:
            yield item[0]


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


def _op_in(cell: CellValue, values: frozenset[CellValue]) -> bool:
    return cell in values


def _op_not_in(cell: CellValue, values: frozenset[CellValue]) -> bool:
    return cell not in values


def _op_like(cell: str, pattern: str) -> bool:
    return _compile_like(pattern, False).fullmatch(cell) is not None


def _op_ilike(cell: str, pattern: str) -> bool:
    return _compile_like(pattern, True).fullmatch(cell) is not None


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
    if not isinstance(column, str):
        raise TypeError("Column name must be str")
    if low in NULL_OPERATORS:
        if value is not None:
            raise ValueError(f"{low!r} only accepts None (got {value!r})")
    elif low in SET_OPERATORS:
        if not isinstance(value, tuple):
            raise TypeError(f"{low!r} requires a list, tuple, or set")
        if None in value:
            raise ValueError(f"{low!r} cannot contain None; use 'is' or 'is not'")
    elif value is None and low not in DISTINCT_OPERATORS:
        raise ValueError(f"{low!r} cannot compare with None; use 'is' or 'is not'")
    return low


def _check_value(column: str, op: str, value: Any, col_type: ColumnType) -> Any:
    """The value as the column's own type holds it."""
    if value is None:
        return None
    if op in SET_OPERATORS:
        return tuple(validate_value(column, col_type, item) for item in value)
    if op in PATTERN_OPERATORS:
        if col_type.name != "text":
            raise TypeError(f"{op!r} requires a text column: {column}")
        if type(value) is not str:
            raise TypeError(f"{op!r} pattern for {column} must be text (str)")
        return value
    return validate_value(column, col_type, value)


def check_conditions(
    conditions: tuple[Condition, ...], columns: dict[str, ColumnDef] | None
) -> tuple[Condition, ...]:
    """The conditions with each operator and value checked and normalized.

    With no columns to check against, only each condition's shape is checked."""
    checked: list[Condition] = []
    for item in conditions:
        if isinstance(item, (AnyOf, AllOf)):
            members = check_conditions(item.conditions, columns)
            checked.append(replace(item, conditions=members))
            continue
        column, raw_op, value = item
        op = _check_shape(column, raw_op, value)
        if columns is not None:
            if column not in columns:
                raise unknown_column(column, columns)
            value = _check_value(column, op, value, columns[column].col_type)
        checked.append((column, op, value))
    return tuple(checked)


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
    compare = (NULLABLE_OPERATORS if columns[column].nullable else OPERATORS)[op]
    wanted = frozenset(value) if isinstance(value, tuple) else value
    # With no NOT to turn it around, an unknown answer is as good as a no.
    return lambda row: compare(row[column], wanted) is True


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
    if op in NULL_OPERATORS:
        return f"{name} {op.upper()} NULL"
    if op in SET_OPERATORS:
        if not value:
            return "1 = 0" if op == "in" else "1 = 1"
        return f"{name} {op.upper()} ({', '.join(show(each) for each in value)})"
    return f"{name} {op.upper()} {show(value)}"
