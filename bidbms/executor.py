"""Iterator-model query planner and execution plan nodes for bidbms."""

from __future__ import annotations

import operator
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import IO

from .aggregates import Accumulator, Aggregate, CountRows, NamedAggregates
from .conditions import (
    SET_OPERATORS,
    Condition,
    condition_columns,
    each_condition,
    format_conditions,
    map_conditions,
    matcher,
)
from .types import (
    CellValue,
    ColumnDef,
    Row,
    open_csv_rows,
    parse_csv_cell,
)

OrderTerm = tuple[str, str, str]

DIRECTIONS = frozenset({"asc", "desc"})
NULLS_ORDERS = frozenset({"first", "last"})


class Source:
    """What a query reads from: a table's file, or the rows of another query."""

    name: str
    columns: dict[str, ColumnDef]

    def read(self, needed: tuple[str, ...], *, qualified: bool) -> SourceNode:
        """The node that reads these columns, named table.column when qualified."""
        raise NotImplementedError


@dataclass(frozen=True)
class TableSource(Source):
    name: str
    columns: dict[str, ColumnDef]
    path: Path

    def read(self, needed: tuple[str, ...], *, qualified: bool) -> SourceNode:
        return Scan(self.path, self.name, self.columns, needed, qualified=qualified)


class QuerySource(Source):
    """A named query. Its columns drop their table, as SQL's do: a selected
    authors.id is id here, and name.id in a join."""

    def __init__(self, name: str, plan: Project) -> None:
        self.name = name
        self.plan = plan
        self.columns = {}
        self.selected: dict[str, str] = {}
        for full, col_def in plan.columns.items():
            short = full.rpartition(".")[2]
            if short in self.columns:
                raise ValueError(
                    f"{name} would have two columns named {short}, from "
                    f"{self.selected[short]} and {full}; select only one of them"
                )
            self.columns[short] = col_def
            self.selected[short] = full

    def read(self, needed: tuple[str, ...], *, qualified: bool) -> SourceNode:
        prefix = f"{self.name}." if qualified else ""
        cells = {prefix + col: self.selected[col] for col in needed}
        return QueryRows(self.plan, self.name, cells)


@dataclass(frozen=True)
class Join:
    """One more source in a query, matched where two columns are equal.

    outer_col is from a source before it, and inner_col is its own."""

    kind: str
    source: Source
    outer_col: str
    inner_col: str


def joined_columns(source: Source, joins: tuple[Join, ...]) -> dict[str, ColumnDef]:
    """The columns of the rows a query reads, named table.column in a join.

    A column an outer join can fill with NULL becomes nullable."""
    if not joins:
        return source.columns
    out = {f"{source.name}.{col}": col_def for col, col_def in source.columns.items()}
    for join in joins:
        if join.kind == "full":
            out = {
                name: replace(col_def, nullable=True)
                for name, col_def in out.items()
            }
        fills_nulls = join.kind in ("left", "full")
        for col, col_def in join.source.columns.items():
            out[f"{join.source.name}.{col}"] = (
                replace(col_def, nullable=True) if fills_nulls else col_def
            )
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


class SourceNode(PlanNode):
    """A node that reads a source, and names the cells of its rows."""

    names: tuple[str, ...]
    reopened: bool = False  # as the inner side of a join is, once per outer row


class Scan(SourceNode):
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
            for col, name in zip(needed, self.names, strict=True)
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
        # A join opens its inner Scan once per outer row, so bytes_read adds up.
        self.close()
        self._file = open(self.path, newline="", encoding="utf-8")  # noqa: SIM115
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


class QueryRows(SourceNode):
    """The rows of a query used as a table. When it is reopened, the query runs
    on the first open only, and each later one gives the same rows again."""

    def __init__(self, child: Project, name: str, cells: dict[str, str]) -> None:
        self.child: PlanNode = child
        self.name = name
        self.cells = cells  # each cell's name here, and in the query's own row
        self.names = tuple(cells)
        self._kept: list[Row] | None = None
        self._rows: Iterator[Row] = iter(())

    def children(self) -> tuple[PlanNode, ...]:
        return (self.child,)

    def set_children(self, children: tuple[PlanNode, ...]) -> None:
        (self.child,) = children

    def extra_stats(self) -> tuple[str, ...]:
        return () if self._kept is None else (f"buffered={len(self._kept):,}",)

    def describe(self) -> str:
        columns = ", ".join(name.rpartition(".")[2] for name in self.names)
        return f"Query {self.name} (columns={columns or '(none)'})"

    def open(self) -> None:
        if not self.reopened:
            self.child.open()
            self._rows = iter(self.child.next, None)
            return
        if self._kept is None:
            self._kept = execute_plan(self.child)
        self._rows = iter(self._kept)

    def next(self) -> Row | None:
        row = next(self._rows, None)
        if row is None:
            return None
        return {name: row[selected] for name, selected in self.cells.items()}


class NestedLoopJoin(PlanNode):
    """Join two inputs by reading the whole inner one for every outer row.

    A full join reads the inner one again at the end, for rows that never matched."""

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


class Subquery(PlanNode):
    """A query inside a condition. It runs once, before the rows are read."""

    def __init__(self, child: Project, number: int, column: str, op: str) -> None:
        self.child: PlanNode = child
        self.number = number
        self.column = column
        self.op = op
        (self.selected,) = child.columns
        self.values: list[CellValue | None] = []

    def children(self) -> tuple[PlanNode, ...]:
        return (self.child,)

    def set_children(self, children: tuple[PlanNode, ...]) -> None:
        (self.child,) = children

    def describe(self) -> str:
        return f"Subquery {self.number}"

    def open(self) -> None:
        self.values = []
        self.child.open()

    def next(self) -> Row | None:
        row = self.child.next()
        if row is not None:
            self.values.append(row[self.selected])
        return row

    def answer(self) -> CellValue | tuple[CellValue | None, ...] | None:
        """What it found: a list for in and not in, and one value for the rest."""
        if self.op in SET_OPERATORS:
            return tuple(self.values)
        if len(self.values) > 1:
            instead = {
                "=": ", or 'in' to match any of them",
                "!=": ", or 'not in' to match none of them",
            }.get(self.op, "")
            raise ValueError(
                f"{self.column} {self.op} takes one value, and the query gave "
                f"{len(self.values)} rows; use an aggregate or .limit(1) in the "
                f"query{instead}"
            )
        return self.values[0] if self.values else None


def subqueries_in(filters: tuple[Condition, ...]) -> tuple[Subquery, ...]:
    """Every subquery the filters compare with."""
    values = (value for _, _, value in each_condition(filters))
    return tuple(value for value in values if isinstance(value, Subquery))


def row_test(
    filters: tuple[Condition, ...],
    columns: dict[str, ColumnDef],
    subqueries: tuple[PlanNode, ...],
) -> Callable[[Row], bool]:
    """Run the filters' subqueries, and return the test of one row."""
    for subquery in subqueries:
        execute_plan(subquery)

    def answered(column: str, op: str, value: object) -> tuple[str, str, object]:
        return (column, op, value.answer() if isinstance(value, Subquery) else value)

    return matcher(map_conditions(filters, answered), columns)


def _without_nulls(
    columns: dict[str, ColumnDef], filters: tuple[Condition, ...]
) -> dict[str, ColumnDef]:
    """The columns once filtered: one that `is not` None can't hold a NULL."""
    alone = (each for each in filters if isinstance(each, tuple))
    kept = {column for column, op, _ in alone if op == "is not"}
    return {
        name: replace(col_def, nullable=False) if name in kept else col_def
        for name, col_def in columns.items()
    }


class Filter(PlanNode):
    """Pull rows from child and return only those that match every filter."""

    def __init__(
        self,
        child: PlanNode,
        columns: dict[str, ColumnDef],
        filters: tuple[Condition, ...],
    ) -> None:
        self.child = child
        self.columns = columns
        self.filters = filters
        self.subqueries: tuple[PlanNode, ...] = subqueries_in(filters)
        self._matches: Callable[[Row], bool] | None = None
        self.removed: int = 0

    def children(self) -> tuple[PlanNode, ...]:
        return (self.child, *self.subqueries)

    def set_children(self, children: tuple[PlanNode, ...]) -> None:
        self.child, *subqueries = children
        self.subqueries = tuple(subqueries)

    def extra_stats(self) -> tuple[str, ...]:
        return (f"removed={self.removed:,}",)

    def describe(self) -> str:
        def show(value: CellValue | Subquery | None) -> str:
            if isinstance(value, Subquery):
                return f"(subquery {value.number})"
            return "NULL" if value is None else repr(value)

        return f"Filter ({format_conditions(self.filters, show)})"

    def open(self) -> None:
        self.removed = 0
        self._matches = row_test(self.filters, self.columns, self.subqueries)
        self.child.open()

    def next(self) -> Row | None:
        assert self._matches is not None
        while (row := self.child.next()) is not None:
            if self._matches(row):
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

    def __init__(self, child: PlanNode, columns: dict[str, ColumnDef]) -> None:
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
    """Blocking node: keep one accumulator per aggregate for each group, then
    return a row per group. With no group key, no rows still make one group."""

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
            for (_, agg), acc in zip(self.aggregates, groups[key], strict=True):
                acc.step(None if agg.column == "*" else row[agg.column])
        if not self.group_by and not groups:
            groups[()] = [agg.function() for _, agg in self.aggregates]
        return [
            dict(zip(self.group_by, key, strict=True))
            | {
                name: acc.finalize()
                for (name, _), acc in zip(self.aggregates, accs, strict=True)
            }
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
        # A join opens its inner side once per outer row, so rows and time add up.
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
    source: Source, joins: tuple[Join, ...], referenced: set[str]
) -> PlanNode:
    """The bottom of a plan: one source, joined to one more for each join.

    Each reads only the columns the query names or its joins compare."""
    referenced = referenced | {
        col for join in joins for col in (join.outer_col, join.inner_col)
    }

    def read(source: Source) -> SourceNode:
        prefix = f"{source.name}." if joins else ""
        needed = tuple(col for col in source.columns if prefix + col in referenced)
        return source.read(needed, qualified=bool(joins))

    base = read(source)
    plan: PlanNode = base
    outer_names = base.names
    for join in joins:
        inner = read(join.source)
        inner.reopened = True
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
    source: Source,
    selected: tuple[str, ...],
    filters: tuple[Condition, ...],
    order_by: tuple[OrderTerm, ...],
    offset: int | None,
    limit: int | None,
    joins: tuple[Join, ...] = (),
    group_by: tuple[str, ...] = (),
    aggregates: NamedAggregates = (),
    having: tuple[Condition, ...] = (),
) -> Project:
    """Build the plan that reads rows, in the order SQL runs its clauses."""
    grouped = bool(group_by or aggregates)
    referenced = set(condition_columns(filters))
    if grouped:
        referenced |= set(group_by)
        referenced |= {agg.column for _, agg in aggregates if agg.column != "*"}
    else:
        referenced |= set(selected) | {col for col, _, _ in order_by}
    plan = _build_source(source, joins, referenced)
    row_columns = joined_columns(source, joins)
    if filters:
        plan = Filter(plan, row_columns, filters)
        row_columns = _without_nulls(row_columns, filters)
    if grouped:
        plan = HashAggregate(plan, group_by, aggregates)
        row_columns = grouped_columns(row_columns, group_by, aggregates)
        if having:
            plan = Filter(plan, row_columns, having)
            row_columns = _without_nulls(row_columns, having)
    if order_by:
        sort_cols = set(selected) | {col for col, _, _ in order_by}
        keep = tuple(col for col in row_columns if col in sort_cols)
        plan = Sort(plan, order_by, keep)
    if offset:
        plan = Offset(plan, offset)
    if limit is not None:
        plan = Limit(plan, limit)
    return Project(plan, {col: row_columns[col] for col in selected})


COUNT_ROWS = Aggregate(CountRows, "*")


def build_count_plan(
    *,
    source: Source,
    filters: tuple[Condition, ...],
    joins: tuple[Join, ...] = (),
) -> PlanNode:
    """Build an execution plan for a COUNT(*) query: an aggregate with no
    group key, answering one row, {"count": n}."""
    referenced = set(condition_columns(filters))
    plan = _build_source(source, joins, referenced)
    if filters:
        plan = Filter(plan, joined_columns(source, joins), filters)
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
    lines += (format_plan(child, _depth=_depth + 1) for child in plan.children())
    return "\n".join(lines)
