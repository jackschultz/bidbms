"""Iterator-model query planner and execution plan nodes for bidbms."""

from __future__ import annotations

import functools
import operator
import re
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import IO, Any

from .aggregates import Accumulator, Aggregate, CountRows, NamedAggregates
from .types import (
    CellValue,
    ColumnDef,
    open_csv_rows,
    parse_csv_cell,
    validate_value,
)

Row = dict[str, CellValue | None]
FilterValue = CellValue | None | tuple[CellValue, ...]
Predicate = tuple[str, str, FilterValue]
OrderTerm = tuple[str, str, str]
TriBool = bool | None

SET_OPERATORS = frozenset({"in", "not in"})
PATTERN_OPERATORS = frozenset({"like", "ilike"})
NULL_OPERATORS = frozenset({"is", "is not"})
DISTINCT_OPERATORS = frozenset({"is distinct from", "is not distinct from"})
DIRECTIONS = frozenset({"asc", "desc"})
NULLS_ORDERS = frozenset({"first", "last"})


@functools.lru_cache(maxsize=256)
def _compile_like(pattern: str, ignore_case: bool) -> re.Pattern[str]:
    """Translate SQL LIKE wildcards (% and _) into a compiled regex."""
    parts: list[str] = []
    for ch in pattern:
        if ch == "%":
            parts.append(".*")
        elif ch == "_":
            parts.append(".")
        else:
            parts.append(re.escape(ch))
    flags = re.DOTALL | (re.IGNORECASE if ignore_case else 0)
    return re.compile("".join(parts), flags)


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


def normalize_op(op: Any) -> str:
    """Validate and normalize a filter operator name."""
    if not isinstance(op, str):
        raise TypeError("Operator must be str")
    low = op.lower()
    if low not in OPERATORS:
        supported = ", ".join(repr(k) for k in OPERATORS)
        raise ValueError(
            f"Unsupported operator: {op!r} (supported: {supported})"
        )
    return low


def validate_filter_shape(col: Any, raw_op: Any, val: Any) -> str:
    """Check schema-free filter shape rules (used by both execution and .sql())."""
    op = normalize_op(raw_op)
    if not isinstance(col, str):
        raise TypeError("Column name must be str")
    if op in NULL_OPERATORS:
        if val is not None:
            raise ValueError(f"{op!r} only accepts None (got {val!r})")
    elif op in DISTINCT_OPERATORS:
        pass
    elif op in SET_OPERATORS:
        if not isinstance(val, (list, tuple, set, frozenset)):
            raise TypeError(f"{op!r} requires a list, tuple, or set")
        if any(item is None for item in val):
            raise ValueError(
                f"{op!r} cannot contain None; use 'is' or 'is not'"
            )
    else:
        if val is None:
            raise ValueError(
                f"{op!r} cannot compare with None; use 'is' or 'is not'"
            )
    return op


def validate_filters(
    columns: dict[str, ColumnDef],
    filters: tuple[tuple[str, str, Any], ...],
) -> tuple[Predicate, ...]:
    """Validate and normalize every (column, op, value) filter."""
    normalized: list[Predicate] = []
    for col, raw_op, val in filters:
        op = validate_filter_shape(col, raw_op, val)
        if col not in columns:
            raise ValueError(f"Unknown column: {col}")
        col_type = columns[col].col_type
        if op in NULL_OPERATORS:
            normalized.append((col, raw_op, None))
        elif op in DISTINCT_OPERATORS:
            if val is None:
                normalized.append((col, raw_op, None))
            else:
                normalized.append(
                    (col, raw_op, validate_value(col, col_type, val))
                )
        elif op in SET_OPERATORS:
            items = tuple(
                validate_value(col, col_type, item) for item in val
            )
            normalized.append((col, raw_op, items))
        elif op in PATTERN_OPERATORS:
            if col_type.name != "text":
                raise TypeError(f"{op!r} requires a text column: {col}")
            if type(val) is not str:
                raise TypeError(f"{op!r} pattern for {col} must be text (str)")
            normalized.append((col, raw_op, val))
        else:
            normalized.append(
                (col, raw_op, validate_value(col, col_type, val))
            )
    return tuple(normalized)


def prepare_checks(
    columns: dict[str, ColumnDef],
    filters: tuple[Predicate, ...],
) -> tuple[tuple[str, Callable[[Any, Any], TriBool], Any], ...]:
    """Bind each filter to its operator function and O(1) set for IN."""
    checks: list[tuple[str, Callable[[Any, Any], TriBool], Any]] = []
    for col, raw_op, val in filters:
        op = normalize_op(raw_op)
        table = NULLABLE_OPERATORS if columns[col].nullable else OPERATORS
        fn = table[op]
        prepared = frozenset(val) if op in SET_OPERATORS else val
        checks.append((col, fn, prepared))
    return tuple(checks)


def row_matches(
    row: Row,
    checks: tuple[tuple[str, Callable[[Any, Any], TriBool], Any], ...],
) -> bool:
    """Three-valued WHERE rule: keep a row only when every predicate is True."""
    return all(fn(row[col], val) is True for col, fn, val in checks)


def format_predicate(col: str, raw_op: str, val: Any) -> str:
    op = normalize_op(raw_op)
    if op == "is":
        return f"{col} IS NULL"
    if op == "is not":
        return f"{col} IS NOT NULL"
    if op in DISTINCT_OPERATORS:
        rhs = "NULL" if val is None else repr(val)
        return f"{col} {op.upper()} {rhs}"
    if op in SET_OPERATORS:
        items = ", ".join(repr(v) for v in val)
        return f"{col} {op.upper()} ({items})"
    if op in PATTERN_OPERATORS:
        return f"{col} {op.upper()} {val!r}"
    return f"{col} {op} {val!r}"


@dataclass(frozen=True)
class Join:
    """One more table in a query, matched where two columns are equal.

    outer_col is a column of the tables before it in the query and inner_col
    is a column of this table. Both are named table.column.
    """

    kind: str
    path: Path
    table: str
    columns: dict[str, ColumnDef]
    outer_col: str
    inner_col: str


def joined_columns(
    table: str, columns: dict[str, ColumnDef], joins: tuple[Join, ...]
) -> dict[str, ColumnDef]:
    """The columns of the rows a query reads.

    With no join they are the table's own. With a join each is named
    table.column, since two tables can share a column name, in the order
    the tables were joined. A left join fills its table's columns with NULL
    for a row with no match; a full outer join can fill either side with NULL.
    """
    if not joins:
        return columns
    out = {f"{table}.{col}": col_def for col, col_def in columns.items()}
    for join in joins:
        if join.kind == "full":
            out = {
                name: replace(col_def, nullable=True)
                for name, col_def in out.items()
            }
        for col, col_def in join.columns.items():
            if join.kind in ("left", "full"):
                col_def = replace(col_def, nullable=True)
            out[f"{join.table}.{col}"] = col_def
    return out


def grouped_columns(
    columns: dict[str, ColumnDef],
    group_by: tuple[str, ...],
    aggregates: NamedAggregates,
) -> dict[str, ColumnDef]:
    """The columns of the rows a grouped query returns: the group key, then
    each aggregate by its name. No other column of the rows read is left,
    since it can hold many values within one group.
    """
    out = {col: columns[col] for col in group_by}
    for name, agg in aggregates:
        out[name] = agg.output_column(columns)
    return out


class PlanNode:
    """Base iterator-model plan node exposing open() / next() / close()."""

    blocking: bool = False

    def children(self) -> tuple[PlanNode, ...]:
        return ()

    def set_children(self, children: tuple[PlanNode, ...]) -> None:
        if children:
            raise TypeError(f"{type(self).__name__} takes no children")

    def extra_stats(self) -> tuple[str, ...]:
        return ()

    def describe(self) -> str:
        return type(self).__name__

    def open(self) -> None:
        for child in self.children():
            child.open()

    def next(self) -> Row | None:
        raise NotImplementedError

    def close(self) -> None:
        for child in self.children():
            child.close()


class Scan(PlanNode):
    """Read rows one at a time from a CSV table file (storage boundary)."""

    def __init__(
        self,
        path: Path,
        table: str,
        columns: dict[str, ColumnDef],
        needed: tuple[str, ...],
        *,
        qualified: bool = False,
    ) -> None:
        self.path = path
        self.table = table
        self.columns = columns
        self.needed = needed
        # In a join, a row names each cell table.column.
        self.names = tuple(
            f"{table}.{col}" if qualified else col for col in needed
        )
        col_index = {col: idx for idx, col in enumerate(columns)}
        self._needed_specs = tuple(
            (col_index[col], name, columns[col])
            for col, name in zip(needed, self.names)
        )
        self.bytes_read: int = 0
        self._file: IO[str] | None = None
        self._rows: Iterator[list[str | None]] | None = None

    def describe(self) -> str:
        cols = ", ".join(self.needed) if self.needed else "(none)"
        return f"Scan (table={self.table}, columns={cols})"

    def extra_stats(self) -> tuple[str, ...]:
        return (f"bytes={self.bytes_read:,}",)

    def open(self) -> None:
        # A join opens its inner Scan once for each outer row, so bytes_read
        # adds up over every open.
        self.close()
        self._file = open(self.path, newline="", encoding="utf-8")
        try:
            self._rows = open_csv_rows(self._file, self.path.name, self.columns)
        except BaseException:
            self.close()
            raise

    def next(self) -> Row | None:
        if self._rows is None:
            return None
        raw = next(self._rows, None)
        if raw is None:
            return None
        return {
            col: parse_csv_cell(col, col_def, raw[idx])
            for idx, col, col_def in self._needed_specs
        }

    def close(self) -> None:
        if self._file is not None:
            try:
                raw_stream = getattr(self._file, "buffer", None)
                if raw_stream is not None and hasattr(raw_stream, "raw"):
                    self.bytes_read += raw_stream.raw.tell()
            except OSError:
                pass
            self._file.close()
            self._file = None
            self._rows = None


class NestedLoopJoin(PlanNode):
    """Join two inputs: for each outer row, read the whole inner input and
    return each pair of rows whose join columns are equal.

    The inner input is opened again for every outer row, so the join reads
    (outer rows × inner rows) inner rows. A NULL in a join column equals
    nothing. A left join also returns an outer row that matched nothing,
    once, with NULL in every inner column; a full outer join additionally
    scans the inner input once more at the end to emit any inner rows that
    matched nothing, with NULL in every outer column.
    """

    def __init__(
        self,
        outer: PlanNode,
        inner: PlanNode,
        outer_col: str,
        inner_col: str,
        kind: str,
        outer_names: tuple[str, ...],
        inner_names: tuple[str, ...],
    ) -> None:
        self.outer = outer
        self.inner = inner
        self.outer_col = outer_col
        self.inner_col = inner_col
        self.kind = kind
        self._no_outer_match: Row = dict.fromkeys(outer_names)
        self._no_inner_match: Row = dict.fromkeys(inner_names)
        self._outer_row: Row | None = None
        self._matched: bool = False
        self._matched_inner: set[int] = set()
        self._inner_idx: int = 0
        self._emitting_unmatched_inner: bool = False

    def children(self) -> tuple[PlanNode, ...]:
        return (self.outer, self.inner)

    def set_children(self, children: tuple[PlanNode, ...]) -> None:
        self.outer, self.inner = children

    def describe(self) -> str:
        names = {
            "inner": "Nested Loop Join",
            "left": "Nested Loop Left Join",
            "full": "Nested Loop Full Join",
        }
        return f"{names[self.kind]} ({self.outer_col} = {self.inner_col})"

    def open(self) -> None:
        # The inner input is opened in next(), once for each outer row.
        self._outer_row = None
        self._matched = False
        self._matched_inner = set()
        self._inner_idx = 0
        self._emitting_unmatched_inner = False
        self.outer.open()

    def next(self) -> Row | None:
        while True:
            if self._emitting_unmatched_inner:
                while (inner_row := self.inner.next()) is not None:
                    idx = self._inner_idx
                    self._inner_idx += 1
                    if idx not in self._matched_inner:
                        return {**self._no_outer_match, **inner_row}
                return None

            if self._outer_row is None:
                self._outer_row = self.outer.next()
                if self._outer_row is None:
                    if self.kind != "full":
                        return None
                    self._emitting_unmatched_inner = True
                    self._inner_idx = 0
                    self.inner.open()
                    continue
                self._matched = False
                self._inner_idx = 0
                self.inner.open()

            key = self._outer_row[self.outer_col]
            while (inner_row := self.inner.next()) is not None:
                idx = self._inner_idx
                self._inner_idx += 1
                if key is not None and inner_row[self.inner_col] == key:
                    self._matched = True
                    if self.kind == "full":
                        self._matched_inner.add(idx)
                    return {**self._outer_row, **inner_row}

            outer_row, self._outer_row = self._outer_row, None
            if self.kind in ("left", "full") and not self._matched:
                return {**outer_row, **self._no_inner_match}


class Filter(PlanNode):
    """Pull rows from child and return only those passing every predicate."""

    def __init__(
        self,
        child: PlanNode,
        columns: dict[str, ColumnDef],
        predicates: tuple[Predicate, ...],
    ) -> None:
        self.child = child
        self.predicates = predicates
        self._checks = prepare_checks(columns, predicates)
        self.removed: int = 0

    def children(self) -> tuple[PlanNode, ...]:
        return (self.child,)

    def set_children(self, children: tuple[PlanNode, ...]) -> None:
        (self.child,) = children

    def extra_stats(self) -> tuple[str, ...]:
        return (f"removed={self.removed:,}",)

    def describe(self) -> str:
        expr = " AND ".join(
            format_predicate(col, op, val)
            for col, op, val in self.predicates
        )
        return f"Filter ({expr})"

    def open(self) -> None:
        self.removed = 0
        self.child.open()

    def next(self) -> Row | None:
        while (row := self.child.next()) is not None:
            if row_matches(row, self._checks):
                return row
            self.removed += 1
        return None


class Sort(PlanNode):
    """Blocking node: pull all matching rows, sort in memory, yield one by one."""

    blocking: bool = True

    def __init__(
        self,
        child: PlanNode,
        order_by: tuple[OrderTerm, ...],
        keep: tuple[str, ...],
    ) -> None:
        self.child = child
        self.order_by = order_by
        self.keep = keep
        self.rows: list[Row] | None = None
        self.index: int = 0
        self.buffered: int = 0

    def children(self) -> tuple[PlanNode, ...]:
        return (self.child,)

    def set_children(self, children: tuple[PlanNode, ...]) -> None:
        (self.child,) = children

    def extra_stats(self) -> tuple[str, ...]:
        return (f"buffered={self.buffered:,}",)

    def describe(self) -> str:
        terms = ", ".join(
            f"{col} {direction.upper()} NULLS {nulls.upper()}"
            for col, direction, nulls in self.order_by
        )
        return f"Sort (by={terms})"

    def open(self) -> None:
        self.rows = None
        self.index = 0
        self.buffered = 0
        self.child.open()

    def next(self) -> Row | None:
        if self.rows is None:
            rows: list[Row] = []
            while (row := self.child.next()) is not None:
                rows.append({col: row[col] for col in self.keep})
            self.buffered = len(rows)
            for col, direction, nulls in reversed(self.order_by):
                present = [r for r in rows if r[col] is not None]
                missing = [r for r in rows if r[col] is None]
                present.sort(
                    key=operator.itemgetter(col),
                    reverse=(direction == "desc"),
                )
                rows = (
                    missing + present
                    if nulls == "first"
                    else present + missing
                )
            self.rows = rows
        if self.index >= len(self.rows):
            return None
        row = self.rows[self.index]
        self.index += 1
        return row

    def close(self) -> None:
        self.rows = None
        self.index = 0
        self.child.close()


class Offset(PlanNode):
    """Pull and discard the first n rows from child before passing rows on."""

    def __init__(self, child: PlanNode, n: int) -> None:
        self.child = child
        self.n = n
        self.skipped: int = 0

    def children(self) -> tuple[PlanNode, ...]:
        return (self.child,)

    def set_children(self, children: tuple[PlanNode, ...]) -> None:
        (self.child,) = children

    def extra_stats(self) -> tuple[str, ...]:
        return (f"skipped={self.skipped:,}",)

    def describe(self) -> str:
        return f"Offset (skip={self.n})"

    def open(self) -> None:
        self.skipped = 0
        self.child.open()

    def next(self) -> Row | None:
        while self.skipped < self.n:
            if self.child.next() is None:
                return None
            self.skipped += 1
        return self.child.next()


class Limit(PlanNode):
    """Return at most n rows from child, then stop calling child.next()."""

    def __init__(self, child: PlanNode, n: int) -> None:
        self.child = child
        self.n = n
        self.returned: int = 0

    def children(self) -> tuple[PlanNode, ...]:
        return (self.child,)

    def set_children(self, children: tuple[PlanNode, ...]) -> None:
        (self.child,) = children

    def describe(self) -> str:
        return f"Limit (count={self.n})"

    def open(self) -> None:
        self.returned = 0
        self.child.open()

    def next(self) -> Row | None:
        if self.returned >= self.n:
            return None
        row = self.child.next()
        if row is None:
            return None
        self.returned += 1
        return row


class Project(PlanNode):
    """Keep only the selected columns in SELECT order."""

    def __init__(self, child: PlanNode, columns: tuple[str, ...]) -> None:
        self.child = child
        self.columns = columns

    def children(self) -> tuple[PlanNode, ...]:
        return (self.child,)

    def set_children(self, children: tuple[PlanNode, ...]) -> None:
        (self.child,) = children

    def describe(self) -> str:
        return f"Project (columns={', '.join(self.columns)})"

    def next(self) -> Row | None:
        row = self.child.next()
        if row is None:
            return None
        return {col: row[col] for col in self.columns}


class HashAggregate(PlanNode):
    """Blocking node: put each row from its child in a hash table keyed by
    the group key, keep one accumulator per aggregate for each group, and
    return one row per group once its child runs out.

    With no group key every row is in the one group, so it returns one row
    even when no row reaches it, and EXPLAIN calls it Aggregate, as
    PostgreSQL does.
    """

    blocking: bool = True

    def __init__(
        self,
        child: PlanNode,
        group_by: tuple[str, ...],
        aggregates: NamedAggregates,
    ) -> None:
        self.child = child
        self.group_by = group_by
        self.aggregates = aggregates
        self.rows: list[Row] | None = None
        self.index: int = 0
        self.groups: int = 0

    def children(self) -> tuple[PlanNode, ...]:
        return (self.child,)

    def set_children(self, children: tuple[PlanNode, ...]) -> None:
        (self.child,) = children

    def extra_stats(self) -> tuple[str, ...]:
        return (f"groups={self.groups:,}",) if self.group_by else ()

    def describe(self) -> str:
        aggs = ", ".join(f"{agg.sql()} AS {name}" for name, agg in self.aggregates)
        if not self.group_by:
            return f"Aggregate ({aggs})"
        keys = f"by={', '.join(self.group_by)}"
        return f"HashAggregate ({keys}; {aggs})" if aggs else f"HashAggregate ({keys})"

    def open(self) -> None:
        self.rows = None
        self.index = 0
        self.groups = 0
        self.child.open()

    def next(self) -> Row | None:
        if self.rows is None:
            self.rows = self._group_rows()
            self.groups = len(self.rows)
        if self.index >= len(self.rows):
            return None
        row = self.rows[self.index]
        self.index += 1
        return row

    def _group_rows(self) -> list[Row]:
        groups: dict[tuple[CellValue | None, ...], list[Accumulator]] = {}
        while (row := self.child.next()) is not None:
            key = tuple(row[col] for col in self.group_by)
            if key not in groups:
                groups[key] = [agg.function() for _, agg in self.aggregates]
            for (_, agg), acc in zip(self.aggregates, groups[key]):
                acc.step(None if agg.column == "*" else row[agg.column])
        if not self.group_by and not groups:
            groups[()] = [agg.function() for _, agg in self.aggregates]
        return [
            dict(zip(self.group_by, key))
            | {name: acc.finalize() for (name, _), acc in zip(self.aggregates, accs)}
            for key, accs in groups.items()
        ]

    def close(self) -> None:
        self.rows = None
        self.index = 0
        self.child.close()


class Analyze(PlanNode):
    """Instrumentation wrapper recording actual rows and timing per node."""

    def __init__(self, inner: PlanNode) -> None:
        self.inner = inner
        self.blocking = inner.blocking
        self.loops: int = 0
        self.rows_out: int = 0
        self.elapsed_s: float = 0.0

    def children(self) -> tuple[PlanNode, ...]:
        return self.inner.children()

    def describe(self) -> str:
        return self.inner.describe()

    def open(self) -> None:
        # rows and time add up over every open: the inner side of a join is
        # opened once for each outer row, and loops says how many times.
        self.loops += 1
        t0 = time.perf_counter()
        self.inner.open()
        self.elapsed_s += time.perf_counter() - t0

    def next(self) -> Row | None:
        t0 = time.perf_counter()
        row = self.inner.next()
        self.elapsed_s += time.perf_counter() - t0
        if row is not None:
            self.rows_out += 1
        return row

    def close(self) -> None:
        t0 = time.perf_counter()
        self.inner.close()
        self.elapsed_s += time.perf_counter() - t0

    def stats(self) -> str:
        parts = [f"rows={self.rows_out:,}"]
        if self.loops > 1:
            parts.append(f"loops={self.loops:,}")
        parts += self.inner.extra_stats()
        parts.append(f"time={self.elapsed_s * 1000:.2f} ms")
        return "[" + ", ".join(parts) + "]"


def wrap_analyze(node: PlanNode) -> Analyze:
    """Wrap every node in a plan tree in place so each records actual stats."""
    if isinstance(node, Analyze):
        return node
    wrapped_children = tuple(wrap_analyze(c) for c in node.children())
    if wrapped_children:
        node.set_children(wrapped_children)
    return Analyze(node)


def _build_source(
    path: Path,
    table: str,
    columns: dict[str, ColumnDef],
    joins: tuple[Join, ...],
    referenced: set[str],
) -> PlanNode:
    """The bottom of a plan: one Scan, or a Scan joined to one more Scan for
    each join, in the order the joins were given.

    Each Scan reads only the columns the query names, counting the columns
    its joins compare.
    """
    referenced = referenced | {
        col for join in joins for col in (join.outer_col, join.inner_col)
    }

    def scan(path: Path, table: str, columns: dict[str, ColumnDef]) -> Scan:
        prefix = f"{table}." if joins else ""
        needed = tuple(col for col in columns if prefix + col in referenced)
        return Scan(path, table, columns, needed, qualified=bool(joins))

    base_scan = scan(path, table, columns)
    plan: PlanNode = base_scan
    outer_names = base_scan.names
    for join in joins:
        inner = scan(join.path, join.table, join.columns)
        plan = NestedLoopJoin(
            plan,
            inner,
            join.outer_col,
            join.inner_col,
            join.kind,
            outer_names,
            inner.names,
        )
        outer_names = outer_names + inner.names
    return plan


def build_plan(
    *,
    path: Path,
    table: str,
    columns: dict[str, ColumnDef],
    selected: tuple[str, ...],
    filters: tuple[Predicate, ...],
    order_by: tuple[OrderTerm, ...],
    offset: int | None,
    limit: int | None,
    joins: tuple[Join, ...] = (),
    group_by: tuple[str, ...] = (),
    aggregates: NamedAggregates = (),
    having: tuple[Predicate, ...] = (),
) -> PlanNode:
    """Build an execution plan for a row-returning query.

    columns are the table's own. With joins, the columns it names are
    table.column. The filters read the rows scanned. A grouped query then
    turns those into one row per group, which having filters, and order_by,
    offset, limit and selected read the grouped rows.
    """
    grouped = bool(group_by or aggregates)
    referenced = {col for col, _, _ in filters}
    if grouped:
        referenced |= set(group_by)
        referenced |= {agg.column for _, agg in aggregates if agg.column != "*"}
    else:
        referenced |= set(selected) | {col for col, _, _ in order_by}
    plan = _build_source(path, table, columns, joins, referenced)
    row_columns = joined_columns(table, columns, joins)
    if filters:
        plan = Filter(plan, row_columns, filters)
    if grouped:
        plan = HashAggregate(plan, group_by, aggregates)
        row_columns = grouped_columns(row_columns, group_by, aggregates)
        if having:
            plan = Filter(plan, row_columns, having)
    if order_by:
        sort_cols = set(selected) | {col for col, _, _ in order_by}
        keep = tuple(col for col in row_columns if col in sort_cols)
        plan = Sort(plan, order_by, keep)
    if offset:
        plan = Offset(plan, offset)
    if limit is not None:
        plan = Limit(plan, limit)
    return Project(plan, selected)


COUNT_ROWS = Aggregate(CountRows, "*")


def build_count_plan(
    *,
    path: Path,
    table: str,
    columns: dict[str, ColumnDef],
    filters: tuple[Predicate, ...],
    joins: tuple[Join, ...] = (),
) -> PlanNode:
    """Build an execution plan for a COUNT(*) query: an aggregate with no
    group key, answering one row, {"count": n}."""
    referenced = {col for col, _, _ in filters}
    plan = _build_source(path, table, columns, joins, referenced)
    if filters:
        plan = Filter(plan, joined_columns(table, columns, joins), filters)
    return HashAggregate(plan, (), (("count", COUNT_ROWS),))


def execute_plan(plan: PlanNode) -> list[Row]:
    """Run any query plan by pulling rows from the root node until None."""
    results: list[Row] = []
    plan.open()
    try:
        while (row := plan.next()) is not None:
            results.append(row)
    finally:
        plan.close()
    return results


def format_plan(plan: PlanNode, *, _depth: int = 0) -> str:
    """Format a query plan top-down (root first, Scan at bottom)."""
    prefix = "" if _depth == 0 else "  " * (_depth - 1) + "-> "
    line = f"{prefix}{plan.describe()}"
    if isinstance(plan, Analyze):
        line += f"  {plan.stats()}"
    lines = [line]
    for child in plan.children():
        lines.append(format_plan(child, _depth=_depth + 1))
    return "\n".join(lines)
