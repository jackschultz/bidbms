"""Iterator-model query planner and execution plan nodes for bidbms."""

from __future__ import annotations

import csv
import functools
import operator
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import IO, Any

from .types import CellValue, ColumnType, validate_value

Row = dict[str, CellValue]
FilterValue = CellValue | tuple[CellValue, ...]
Predicate = tuple[str, str, FilterValue]
OrderTerm = tuple[str, str]

SET_OPERATORS = frozenset({"in", "not in"})
PATTERN_OPERATORS = frozenset({"like", "ilike"})
DIRECTIONS = frozenset({"asc", "desc"})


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


OPERATORS: dict[str, Callable[[Any, Any], bool]] = {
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


def validate_filters(
    columns: dict[str, ColumnType],
    filters: tuple[tuple[str, str, Any], ...],
) -> tuple[Predicate, ...]:
    """Validate and normalize every (column, op, value) filter."""
    normalized: list[Predicate] = []
    for col, raw_op, val in filters:
        op = normalize_op(raw_op)
        if not isinstance(col, str):
            raise TypeError("Column name must be str")
        if col not in columns:
            raise ValueError(f"Unknown column: {col}")
        col_type = columns[col]
        if op in SET_OPERATORS:
            if not isinstance(val, (list, tuple, set, frozenset)):
                raise TypeError(
                    f"{op!r} requires a list, tuple, or set of "
                    f"{col_type.name} values"
                )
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
    filters: tuple[Predicate, ...],
) -> tuple[tuple[str, Callable[[Any, Any], bool], Any], ...]:
    """Bind each filter to its operator function and O(1) set for IN."""
    checks: list[tuple[str, Callable[[Any, Any], bool], Any]] = []
    for col, raw_op, val in filters:
        op = normalize_op(raw_op)
        fn = OPERATORS[op]
        prepared = frozenset(val) if op in SET_OPERATORS else val
        checks.append((col, fn, prepared))
    return tuple(checks)


def row_matches(
    row: Row,
    checks: tuple[tuple[str, Callable[[Any, Any], bool], Any], ...],
) -> bool:
    return all(fn(row[col], val) for col, fn, val in checks)


def format_predicate(col: str, raw_op: str, val: Any) -> str:
    op = normalize_op(raw_op)
    if op in SET_OPERATORS:
        items = ", ".join(repr(v) for v in val)
        return f"{col} {op.upper()} ({items})"
    if op in PATTERN_OPERATORS:
        return f"{col} {op.upper()} {val!r}"
    return f"{col} {op} {val!r}"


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
        columns: dict[str, ColumnType],
        needed: tuple[str, ...],
    ) -> None:
        self.path = path
        self.table = table
        self.columns = columns
        self.needed = needed
        self._parsers = tuple((col, columns[col].from_csv) for col in needed)
        self.bytes_read: int = 0
        self._file: IO[str] | None = None
        self._reader: csv.DictReader[str] | None = None

    def describe(self) -> str:
        cols = ", ".join(self.needed) if self.needed else "(none)"
        return f"Scan (table={self.table}, columns={cols})"

    def extra_stats(self) -> tuple[str, ...]:
        return (f"bytes={self.bytes_read:,}",)

    def open(self) -> None:
        self.close()
        self.bytes_read = 0
        self._file = open(self.path, newline="", encoding="utf-8")
        try:
            reader = csv.DictReader(self._file)
            if reader.fieldnames != list(self.columns):
                raise ValueError(
                    f"{self.path.name} header {reader.fieldnames} "
                    f"does not match structure {list(self.columns)}"
                )
            self._reader = reader
        except BaseException:
            self.close()
            raise

    def next(self) -> Row | None:
        if self._reader is None:
            return None
        raw = next(self._reader, None)
        if raw is None:
            return None
        return {col: parse(raw[col]) for col, parse in self._parsers}

    def close(self) -> None:
        if self._file is not None:
            try:
                raw_stream = getattr(self._file, "buffer", None)
                if raw_stream is not None and hasattr(raw_stream, "raw"):
                    self.bytes_read = raw_stream.raw.tell()
            except OSError:
                pass
            self._file.close()
            self._file = None
            self._reader = None


class Filter(PlanNode):
    """Pull rows from child and return only those passing every predicate."""

    def __init__(
        self,
        child: PlanNode,
        predicates: tuple[Predicate, ...],
    ) -> None:
        self.child = child
        self.predicates = predicates
        self._checks = prepare_checks(predicates)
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
            f"{col} {direction.upper()}" for col, direction in self.order_by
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
            for col, direction in reversed(self.order_by):
                rows.sort(
                    key=operator.itemgetter(col),
                    reverse=(direction == "desc"),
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


class Count(PlanNode):
    """Blocking aggregate: pull every matching row into one integer counter."""

    blocking: bool = True

    def __init__(self, child: PlanNode) -> None:
        self.child = child
        self.done: bool = False

    def children(self) -> tuple[PlanNode, ...]:
        return (self.child,)

    def set_children(self, children: tuple[PlanNode, ...]) -> None:
        (self.child,) = children

    def describe(self) -> str:
        return "Aggregate (COUNT(*))"

    def open(self) -> None:
        self.done = False
        self.child.open()

    def next(self) -> Row | None:
        if self.done:
            return None
        total = 0
        while self.child.next() is not None:
            total += 1
        self.done = True
        return {"count": total}


class Analyze(PlanNode):
    """Instrumentation wrapper recording actual rows and timing per node."""

    def __init__(self, inner: PlanNode) -> None:
        self.inner = inner
        self.blocking = inner.blocking
        self.rows_out: int = 0
        self.elapsed_s: float = 0.0

    def children(self) -> tuple[PlanNode, ...]:
        return self.inner.children()

    def describe(self) -> str:
        return self.inner.describe()

    def open(self) -> None:
        self.rows_out = 0
        self.elapsed_s = 0.0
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
        parts = [f"rows={self.rows_out:,}", *self.inner.extra_stats()]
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


def build_plan(
    *,
    path: Path,
    table: str,
    columns: dict[str, ColumnType],
    selected: tuple[str, ...],
    filters: tuple[Predicate, ...],
    order_by: tuple[OrderTerm, ...],
    offset: int | None,
    limit: int | None,
) -> PlanNode:
    """Build an execution plan for a row-returning query."""
    referenced = (
        set(selected)
        | {col for col, _, _ in filters}
        | {col for col, _ in order_by}
    )
    needed = tuple(col for col in columns if col in referenced)
    plan: PlanNode = Scan(path, table, columns, needed)
    if filters:
        plan = Filter(plan, filters)
    if order_by:
        sort_cols = set(selected) | {col for col, _ in order_by}
        keep = tuple(col for col in columns if col in sort_cols)
        plan = Sort(plan, order_by, keep)
    if offset:
        plan = Offset(plan, offset)
    if limit is not None:
        plan = Limit(plan, limit)
    return Project(plan, selected)


def build_count_plan(
    *,
    path: Path,
    table: str,
    columns: dict[str, ColumnType],
    filters: tuple[Predicate, ...],
) -> PlanNode:
    """Build an execution plan for a COUNT(*) aggregate query."""
    referenced = {col for col, _, _ in filters}
    needed = tuple(col for col in columns if col in referenced)
    plan: PlanNode = Scan(path, table, columns, needed)
    if filters:
        plan = Filter(plan, filters)
    return Count(plan)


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
