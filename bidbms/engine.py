"""A CSV-backed database engine with strict types, keys, sequences, and a planner."""

from __future__ import annotations

import itertools
import keyword
import os
import re
import shutil
import tempfile
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, overload

from .aggregates import Aggregate, NamedAggregates
from .conditions import (
    AllOf,
    AnyOf,
    Condition,
    QueryValue,
    check_conditions,
    check_shapes,
    comparable,
    condition_columns,
    format_conditions,
    one_condition,
)
from .executor import (
    DIRECTIONS,
    NULLS_ORDERS,
    Join,
    OrderTerm,
    PlanNode,
    Project,
    QuerySource,
    Source,
    Subquery,
    TableSource,
    build_count_plan,
    build_plan,
    execute_plan,
    format_plan,
    grouped_columns,
    joined_columns,
    row_test,
    subqueries_in,
    wrap_analyze,
)
from .types import (
    TYPES,
    CellValue,
    ColumnDef,
    ColumnType,
    IntegrityError,
    Row,
    append_csv_rows,
    encode_csv_cell,
    open_csv_rows,
    parse_csv_cell,
    read_csv_import,
    resolve_type,
    unknown_column,
    validate_value,
    write_csv_row,
)

# Lowercase letters, digits and underscores, starting with a letter.
NAME = re.compile(r"[a-z][a-z0-9_]*")
STRUCTURE = "_structure"
STRUCTURE_COLUMNS: dict[str, ColumnDef] = {
    "table": ColumnDef(TYPES["text"]),
    "column": ColumnDef(TYPES["text"]),
    "type": ColumnDef(TYPES["text"]),
    "nullable": ColumnDef(TYPES["bool"]),
    "default": ColumnDef(TYPES["text"], nullable=True),
}
# A default is null, nextval(<sequence>), 'quoted text', or the type's CSV value.
NEXTVAL = re.compile(r"nextval\(([a-z][a-z0-9_]*)\)")
# One row per column of each key: primary, then unique, then foreign.
KEYS = "_keys"
KEYS_COLUMNS: dict[str, ColumnDef] = {
    "table": ColumnDef(TYPES["text"]),
    "constraint": ColumnDef(TYPES["int"]),
    "kind": ColumnDef(TYPES["text"]),
    "position": ColumnDef(TYPES["int"]),
    "column": ColumnDef(TYPES["text"]),
    "ref_table": ColumnDef(TYPES["text"], nullable=True),
    "ref_column": ColumnDef(TYPES["text"], nullable=True),
}
SEQUENCES = "_sequences"
SEQUENCE_COLUMNS: dict[str, ColumnDef] = {
    "name": ColumnDef(TYPES["text"]),
    "last_value": ColumnDef(TYPES["int"]),
    "is_called": ColumnDef(TYPES["bool"]),
}


class _NoDefault:
    def __repr__(self) -> str:
        return "<NO_DEFAULT>"


_NO_DEFAULT = _NoDefault()


@dataclass(frozen=True)
class Column:
    """Public column declaration for BIDBMS.create_table()."""

    type: str
    nullable: bool = False
    default: Any = _NO_DEFAULT


@dataclass(frozen=True)
class _ForeignKey:
    """A column whose value, unless NULL, is the primary key of a row in
    ref_table."""

    column: str
    ref_table: str
    ref_column: str


@dataclass(frozen=True)
class _TableSchema:
    columns: dict[str, ColumnDef]
    primary_key: tuple[str, ...]
    unique: tuple[tuple[str, ...], ...] = ()
    foreign_keys: tuple[_ForeignKey, ...] = ()

    def fresh_keys(self) -> list[_SeenKeys]:
        """Every key a row must not repeat, with no rows seen yet."""
        return [
            _SeenKeys("primary key", self.primary_key),
            *(_SeenKeys("unique key", cols) for cols in self.unique),
        ]


SYSTEM_TABLES: dict[str, _TableSchema] = {
    STRUCTURE: _TableSchema(
        columns=STRUCTURE_COLUMNS,
        primary_key=("table", "column"),
    ),
    KEYS: _TableSchema(
        columns=KEYS_COLUMNS,
        primary_key=("table", "constraint", "position"),
        unique=(("table", "constraint", "column"),),
    ),
    SEQUENCES: _TableSchema(
        columns=SEQUENCE_COLUMNS,
        primary_key=("name",),
    ),
}


def _validate_name(kind: str, name: str) -> None:
    if not isinstance(name, str) or not NAME.fullmatch(name) or keyword.iskeyword(name):
        raise ValueError(f"Bad {kind} name: {name}")


def _normalize_key(
    kind: str, cols: str | tuple[str, ...], columns: dict[str, ColumnDef]
) -> tuple[str, ...]:
    key: tuple[str, ...]
    if isinstance(cols, str):
        key = (cols,)
    elif isinstance(cols, tuple):
        if not cols:
            raise ValueError(f"{kind} requires at least one column")
        for col in cols:
            if not isinstance(col, str):
                raise TypeError(f"{kind} column names must be str")
        key = cols
    else:
        raise TypeError(f"{kind} must be a column name or tuple of column names")
    seen: set[str] = set()
    for col in key:
        if col not in columns:
            raise ValueError(f"Unknown column in {kind}: {col}")
        if col in seen:
            raise ValueError(f"Duplicate column in {kind}: {col}")
        if kind == "primary_key" and columns[col].nullable:
            raise ValueError(f"Primary key column cannot be nullable: {col}")
        seen.add(col)
    return key


def _normalize_unique(
    unique: list[str | tuple[str, ...]] | None,
    columns: dict[str, ColumnDef],
) -> tuple[tuple[str, ...], ...]:
    if unique is None:
        return ()
    if not isinstance(unique, list):
        raise TypeError(
            "unique must be a list of column names or composite tuples, "
            "e.g. unique=['email'] or unique=[('title', 'author', 'copy')]"
        )
    return tuple(_normalize_key("unique", item, columns) for item in unique)


def _resolve_foreign_keys(
    foreign_keys: dict[str, tuple[str, str]] | None,
    columns: dict[str, ColumnDef],
    schemas: dict[str, _TableSchema],
) -> tuple[_ForeignKey, ...]:
    """Check that each one points at the primary key of a table that exists,
    and that the two columns share a type."""
    if foreign_keys is None:
        return ()
    if not isinstance(foreign_keys, dict):
        raise TypeError(
            "foreign_keys must map a column to the (table, column) it "
            "points at, e.g. foreign_keys={'book_id': ('books', 'id')}"
        )
    resolved: list[_ForeignKey] = []
    for col, target in foreign_keys.items():
        if col not in columns:
            raise ValueError(f"Unknown column in foreign_keys: {col}")
        if not (
            isinstance(target, tuple)
            and len(target) == 2
            and all(isinstance(part, str) for part in target)
        ):
            raise TypeError(
                f"foreign_keys[{col!r}] must be a (table, column) tuple, "
                "e.g. ('books', 'id')"
            )
        ref_table, ref_column = target
        if ref_table not in schemas or ref_table in SYSTEM_TABLES:
            raise ValueError(f"Unknown table in foreign_keys: {ref_table}")
        referenced = schemas[ref_table]
        if referenced.primary_key != (ref_column,):
            raise ValueError(
                f"A foreign key must point at a primary key: "
                f"{ref_column} is not the primary key of {ref_table}"
            )
        mine = columns[col].col_type.name
        theirs = referenced.columns[ref_column].col_type.name
        if mine != theirs:
            raise ValueError(
                f"Foreign key types differ: {col} is {mine} and "
                f"{ref_table}.{ref_column} is {theirs}"
            )
        resolved.append(_ForeignKey(col, ref_table, ref_column))
    return tuple(resolved)


def _resolve_columns(
    columns: dict[str, str | Column],
) -> dict[str, ColumnDef]:
    resolved: dict[str, ColumnDef] = {}
    for col, spec in columns.items():
        _validate_name("column", col)
        if isinstance(spec, Column):
            if type(spec.nullable) is not bool:
                raise TypeError(
                    f"nullable for {col} must be bool (True or False)"
                )
            col_type = resolve_type(spec.type, col=col)
            nullable = spec.nullable
            default = spec.default
        else:
            col_type = resolve_type(spec, col=col)
            nullable = False
            default = _NO_DEFAULT

        if default is _NO_DEFAULT:
            resolved[col] = ColumnDef(col_type=col_type, nullable=nullable)
        elif isinstance(default, Sequence):
            if col_type.name != "int":
                raise TypeError(
                    f"A sequence default needs an int column: {col}"
                )
            resolved[col] = ColumnDef(
                col_type=col_type,
                nullable=nullable,
                sequence_default=default._name,
            )
        elif default is None:
            if not nullable:
                raise ValueError(
                    f"Non-nullable column cannot default to NULL: {col}"
                )
            resolved[col] = ColumnDef(
                col_type=col_type,
                nullable=True,
                has_static_default=True,
                static_default=None,
            )
        else:
            resolved[col] = ColumnDef(
                col_type=col_type,
                nullable=nullable,
                has_static_default=True,
                static_default=validate_value(col, col_type, default),
            )
    return resolved


def _format_default(col_def: ColumnDef) -> str | None:
    if col_def.sequence_default is not None:
        return f"nextval({col_def.sequence_default})"
    if col_def.has_static_default:
        val = col_def.static_default
        if val is None:
            return "null"
        if col_def.col_type.name == "text":
            assert isinstance(val, str)
            return "'" + val.replace("'", "''") + "'"
        return col_def.col_type.to_csv(val)
    return None


def _parse_default(
    raw: str | None, col_type: ColumnType, nullable: bool
) -> tuple[str | None, bool, CellValue | None]:
    if raw is None:
        return None, False, None
    if raw == "null":
        if not nullable:
            raise ValueError(f"Unsupported default: {raw}")
        return None, True, None
    match = NEXTVAL.fullmatch(raw)
    if match is not None:
        if col_type.name != "int":
            raise ValueError(f"Unsupported default: {raw}")
        return match.group(1), False, None
    if col_type.name == "text":
        if len(raw) >= 2 and raw.startswith("'") and raw.endswith("'"):
            inner = raw[1:-1]
            if "'" not in inner.replace("''", ""):
                return None, True, inner.replace("''", "'")
        raise ValueError(f"Unsupported default: {raw}")
    try:
        return None, True, col_type.from_csv(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Unsupported default: {raw}") from exc


def _encode_row(columns: dict[str, ColumnDef], row: Row) -> list[str | None]:
    return [
        encode_csv_cell(col_def, row[col])
        for col, col_def in columns.items()
    ]


class _SeenKeys:
    """One primary key or unique rule, and its values in the rows seen so far."""

    def __init__(self, label: str, columns: tuple[str, ...]) -> None:
        self.label = label
        self.columns = columns
        self.values: set[tuple[CellValue | None, ...]] = set()

    def check(self, row: Row) -> tuple[CellValue | None, ...] | None:
        """The row's key, refused if already seen. A key with a NULL equals no
        other, so it answers None."""
        key = tuple(row[col] for col in self.columns)
        if None in key:
            return None
        if key in self.values:
            shown = ", ".join(
                f"{col}={val!r}" for col, val in zip(self.columns, key, strict=True)
            )
            raise IntegrityError(f"Duplicate {self.label}: {shown}")
        return key

    def add(self, row: Row) -> None:
        key = self.check(row)
        if key is not None:
            self.values.add(key)


class _SequenceFill:
    """Fills one column with its sequence's next free numbers.

    next_free is shared by every column that draws from the same sequence.
    """

    def __init__(self, col: str, sequence: str, next_free: dict[str, int]) -> None:
        self.col = col
        self.sequence = sequence
        self.next_free = next_free
        self.first = next_free[sequence]
        self.taken: set[int] = set()

    def skip(self, row: Row) -> None:
        """Never hand out the number this row already holds."""
        value = row.get(self.col)
        if isinstance(value, int) and value >= self.first:
            self.taken.add(value)

    def fill(self, row: Row) -> None:
        if self.col in row:
            return
        value = self.next_free[self.sequence]
        while value in self.taken:
            value += 1
        row[self.col] = TYPES["int"].validate(value)
        self.taken.add(value)
        self.next_free[self.sequence] = value + 1


@dataclass(frozen=True)
class Sequence:
    """A named counter in _sequences.csv. No table owns it, and it is
    never a key. A column uses one only as its default."""

    _db: BIDBMS = field(repr=False)
    _name: str

    def next(self) -> int:
        """Advance the counter and return its next value.

        It looks at no table, so after a set() back it can repeat a value."""
        last_value, is_called = self._db._read_sequence(self._name)
        value = last_value + 1 if is_called else last_value
        TYPES["int"].validate(value)
        self._db._write_sequence(self._name, value, True)
        return value

    def current(self) -> int:
        """Return the last value handed out by this sequence."""
        last_value, is_called = self._db._read_sequence(self._name)
        if not is_called:
            raise ValueError(
                f"Sequence has not been called yet: {self._name}"
            )
        return last_value

    def set(self, value: int) -> None:
        """Set the sequence's last_value (next() will return value + 1)."""
        TYPES["int"].validate(value)
        self._db._read_sequence(self._name)
        self._db._write_sequence(self._name, value, True)


@dataclass(frozen=True)
class QueryTable:
    """A query with a name, which can stand where a table goes."""

    query: Query
    name: str


def _require_table(table: object) -> None:
    if isinstance(table, Query):
        raise TypeError('To use a query as a table, name it: query.as_table("name")')
    if not isinstance(table, (str, QueryTable)):
        raise TypeError(f"A table is a name or query.as_table(...), not {table!r}")


@dataclass(frozen=True)
class Query(QueryValue):
    """An immutable query that starts from one table and can join more."""

    _db: BIDBMS = field(repr=False)
    _table: str | QueryTable
    # kind ("inner", "left", or "full"), the table, and the two columns to compare
    _joins: tuple[tuple[str, str | QueryTable, Any], ...] = ()
    _filters: tuple[Condition, ...] = ()
    _select: tuple[str, ...] | None = None
    _order_by: tuple[tuple[str, str, str], ...] = ()
    _limit: int | None = None
    _offset: int | None = None
    _group_by: tuple[str, ...] = ()
    _aggregates: NamedAggregates = ()
    _having: tuple[Condition, ...] = ()

    if not TYPE_CHECKING:  # or a type checker would accept any name

        def __getattr__(self, name: str) -> Any:
            # Python would suggest where(), which would make an OR an AND.
            if name.startswith("or_") or name.endswith("_any"):
                message = f"Query has no {name}(); for OR, write .where(any_of(...))"
                raise AttributeError(message, name=name, obj=None)
            if name in ("as_", "alias", "named", "subquery"):
                message = (
                    f"Query has no {name}(); to use a query as a table, "
                    f'write .as_table("name")'
                )
                raise AttributeError(message, name=name, obj=None)
            raise AttributeError(f"Query has no {name}()", name=name, obj=self)

    def as_table(self, name: str) -> QueryTable:
        """Name this query, to stand where a table goes: in db.table() or a join."""
        _validate_name("table", name)
        return QueryTable(self, name)

    @property
    def _table_name(self) -> str:
        return self._table if isinstance(self._table, str) else self._table.name

    def _table_path(self) -> Path:
        return self._db.data_dir / f"{self._table_name}.csv"

    def join(self, table: str | QueryTable, *, on: tuple[str, str]) -> Query:
        """Add a table with an inner join: a row for each pair of rows whose
        two columns are equal, e.g. .join("books", on=("loans.book_id",
        "books.id")). From here every column is named table.column."""
        return replace(self, _joins=self._joins + (("inner", table, on),))

    def left_join(self, table: str | QueryTable, *, on: tuple[str, str]) -> Query:
        """Add a table with a left join: an inner join that also keeps each
        row so far that matched nothing, with NULL in the new table's
        columns."""
        return replace(self, _joins=self._joins + (("left", table, on),))

    def full_join(self, table: str | QueryTable, *, on: tuple[str, str]) -> Query:
        """Add a table with a full outer join: keeps matched pairs, unmatched
        rows from the left (with NULL on the right), and unmatched rows from
        the right (with NULL on the left)."""
        return replace(self, _joins=self._joins + (("full", table, on),))

    def select(self, *columns: str) -> Query:
        return replace(self, _select=columns)

    @overload
    def where(self, column: str, op: str, value: Any, /) -> Query: ...
    @overload
    def where(self, group: AnyOf | AllOf, /) -> Query: ...
    def where(self, *condition: Any) -> Query:
        """Keep the rows that match a column, an operator and a value, or one
        any_of() or all_of(). Each further where() must match too."""
        added = one_condition("where", condition)
        return replace(self, _filters=(*self._filters, added))

    def group_by(self, *columns: str) -> Query:
        """Group the rows read by one or more columns, the group key, so the
        query returns one row for each different value of the key."""
        if self._group_by:
            raise ValueError("group_by() can only be called once")
        if not columns:
            raise ValueError("group_by() requires at least one column")
        seen: set[str] = set()
        for col in columns:
            if not isinstance(col, str):
                raise TypeError("group_by() column names must be str")
            if col in seen:
                raise ValueError(f"Duplicate column in group_by(): {col}")
            seen.add(col)
        return replace(self, _group_by=columns)

    def aggregate(self, /, **aggs: Aggregate) -> Query:
        """Add totals by name, as in aggregate(total=fn.sum("pages")).
        Without group_by() every row is in one group."""
        if not aggs:
            raise ValueError("aggregate() requires at least one aggregate")
        for name, agg in aggs.items():
            _validate_name("aggregate", name)
            if name in dict(self._aggregates):
                raise ValueError(f"Duplicate aggregate name: {name}")
            if not isinstance(agg, Aggregate):
                raise TypeError(
                    f"aggregate({name}=...) takes a function, "
                    f'such as fn.sum("pages"), not {agg!r}'
                )
        return replace(self, _aggregates=(*self._aggregates, *aggs.items()))

    @overload
    def having(self, column: str, op: str, value: Any, /) -> Query: ...
    @overload
    def having(self, group: AnyOf | AllOf, /) -> Query: ...
    def having(self, *condition: Any) -> Query:
        """Filter the grouped rows as where() filters the rows read, naming
        the group key or an aggregate, e.g. .having("book_count", ">=", 2)."""
        added = one_condition("having", condition)
        return replace(self, _having=(*self._having, added))

    def order_by(
        self, column: str, direction: str = "asc", *, nulls: str = "last"
    ) -> Query:
        return replace(
            self, _order_by=self._order_by + ((column, direction, nulls),)
        )

    def limit(self, n: int) -> Query:
        return replace(self, _limit=n)

    def offset(self, n: int) -> Query:
        return replace(self, _offset=n)

    def _validate_order_by_shape(self) -> tuple[OrderTerm, ...]:
        normalized: list[OrderTerm] = []
        for col, direction, nulls in self._order_by:
            if not isinstance(col, str):
                raise TypeError("order_by() column name must be str")
            if not isinstance(direction, str):
                raise TypeError("order_by() direction must be str")
            low = direction.lower()
            if low not in DIRECTIONS:
                raise ValueError(
                    f"Unsupported sort direction: {direction!r} "
                    "(expected 'asc' or 'desc')"
                )
            if not isinstance(nulls, str):
                raise TypeError("order_by() nulls must be str")
            low_nulls = nulls.lower()
            if low_nulls not in NULLS_ORDERS:
                raise ValueError(
                    f"Unsupported nulls order: {nulls!r} "
                    "(expected 'first' or 'last')"
                )
            normalized.append((col, low, low_nulls))
        return tuple(normalized)

    def _validate_order_by(
        self, columns: dict[str, ColumnDef]
    ) -> tuple[OrderTerm, ...]:
        normalized = self._validate_order_by_shape()
        for col, _, _ in normalized:
            if col not in columns:
                raise unknown_column(col, columns)
        return normalized

    def _validate_bound(self, name: str, value: int | None) -> int | None:
        if value is None:
            return None
        if type(value) is not int:
            raise TypeError(f"{name}() requires a non-negative int")
        if value < 0:
            raise ValueError(f"{name}() requires a non-negative int")
        return value

    def sql(self, *, count: bool = False) -> tuple[str, list[Any]]:
        """Format this query as a SELECT and its parameters, for reading.

        Names are not quoted, so one that is an SQL keyword will not run."""
        join_words = {
            "inner": "JOIN",
            "left": "LEFT JOIN",
            "full": "FULL OUTER JOIN",
        }
        params: list[Any] = []

        def named(table: str | QueryTable) -> str:
            if isinstance(table, str):
                return table
            text, inner_params = table.query.sql()
            params.extend(inner_params)
            return f"({text}) AS {table.name}"

        _require_table(self._table)
        source = named(self._table)
        for kind, table, (left, right) in self._validate_joins_shape():
            source += f" {join_words[kind]} {named(table)} ON {left} = {right}"
        agg_exprs = {name: agg.sql() for name, agg in self._aggregates}
        if count:
            self._require_no_read_clauses("sql(count=True)", joins=True)
            parts = [f"SELECT COUNT(*) FROM {source}"]
            order_terms: tuple[OrderTerm, ...] = ()
            limit_val: int | None = None
            offset_val: int | None = None
        else:
            self._require_having_grouped()
            selected = self._require_select("sql")
            if selected == ("*",) and self._grouped:
                selected = (*self._group_by, *agg_exprs)
            cols = ", ".join(
                f"{agg_exprs[col]} AS {col}" if col in agg_exprs else col
                for col in selected
            )
            order_terms = self._validate_order_by_shape()
            limit_val = self._validate_bound("limit", self._limit)
            offset_val = self._validate_bound("offset", self._offset)
            parts = [f"SELECT {cols} FROM {source}"]

        def mark(value: Any) -> str:
            if isinstance(value, Query):
                value._require_one_column()
                text, inner_params = value.sql()
                params.extend(inner_params)
                return f"({text})"
            params.append(value)
            return "?"

        if self._filters:
            filters = check_shapes(self._filters)
            parts.append("WHERE " + format_conditions(filters, mark))
        if self._group_by:
            parts.append("GROUP BY " + ", ".join(self._group_by))
        if self._having:
            having = check_shapes(self._having)
            parts.append("HAVING " + format_conditions(having, mark, agg_exprs))
        if order_terms:
            terms = ", ".join(
                f"{col} {direction.upper()} NULLS {nulls.upper()}"
                for col, direction, nulls in order_terms
            )
            parts.append("ORDER BY " + terms)
        if limit_val is not None:
            parts.append(f"LIMIT {limit_val}")
        if offset_val is not None:
            parts.append(f"OFFSET {offset_val}")
        return " ".join(parts), params

    def _validate_joins_shape(
        self,
    ) -> tuple[tuple[str, str | QueryTable, tuple[str, str]], ...]:
        """Check each join's shape, which needs no disk read."""
        for _kind, table, on in self._joins:
            _require_table(table)
            if not (
                isinstance(on, tuple)
                and len(on) == 2
                and all(isinstance(col, str) for col in on)
            ):
                raise TypeError(
                    "on must be a pair of table.column names, "
                    "e.g. on=('loans.book_id', 'books.id')"
                )
        return self._joins

    def _resolve_sources(self) -> tuple[Source, tuple[Join, ...]]:
        """Check the tables and queries this one reads from, in the order given.

        A name is in a query once, so a table joins itself only as a query."""
        schemas = self._db._load_schemas()
        first = self._resolve_source(self._table, schemas)
        in_query = {first.name: first}
        joins: list[Join] = []
        for kind, table, on in self._validate_joins_shape():
            source = self._resolve_source(table, schemas)
            if source.name in in_query:
                raise ValueError(f"Table is already in the query: {source.name}")
            left, right = (name.partition(".")[0] for name in on)
            if left == source.name and right in in_query:
                inner_col, outer_col = on
            elif right == source.name and left in in_query:
                outer_col, inner_col = on
            else:
                raise ValueError(
                    f"on must compare a column of {source.name} with a column of "
                    f"a table already in the query, each named table.column: "
                    f"{on[0]} = {on[1]}"
                )
            in_query[source.name] = source
            types: list[str] = []
            for name in (outer_col, inner_col):
                owner, _, col = name.partition(".")
                columns = in_query[owner].columns
                if col not in columns:
                    raise unknown_column(name, (f"{owner}.{each}" for each in columns))
                types.append(columns[col].col_type.name)
            if not comparable(*types):
                raise TypeError(
                    f"Join columns differ in type: {outer_col} is {types[0]} "
                    f"and {inner_col} is {types[1]}"
                )
            joins.append(Join(kind, source, outer_col, inner_col))
        return first, tuple(joins)

    def _resolve_source(
        self, table: str | QueryTable, schemas: dict[str, _TableSchema]
    ) -> Source:
        _require_table(table)
        if isinstance(table, QueryTable):
            self._require_same_database(table.query)
            return QuerySource(table.name, table.query._plan_read("as_table"))
        if table not in schemas:
            raise ValueError(f"Unknown table: {table}")
        path = self._db.data_dir / f"{table}.csv"
        return TableSource(table, schemas[table].columns, path)

    def _require_same_database(self, inner: Query) -> None:
        if inner._db.data_dir != self._db.data_dir:
            raise ValueError("A query inside another must read the same database")

    def _require_qualified(self) -> None:
        """In a join every table column is named table.column, since two tables
        can share a column name. Named aggregate outputs stay bare."""
        if not self._joins:
            return
        agg_names = dict(self._aggregates)
        input_names = (
            *condition_columns(self._filters),
            *self._group_by,
            *(agg.column for _, agg in self._aggregates if agg.column != "*"),
        )
        post_names = (
            *(self._select or ()),
            *condition_columns(self._having),
            *(col for col, _, _ in self._order_by),
        )
        for name in input_names:
            if isinstance(name, str) and "." not in name:
                raise ValueError(
                    f"Unknown column: {name}; in a join, name each column "
                    f"as table.column"
                )
        for name in post_names:
            if (
                isinstance(name, str)
                and name != "*"
                and name not in agg_names
                and "." not in name
            ):
                raise ValueError(
                    f"Unknown column: {name}; in a join, name each column "
                    f"as table.column"
                )

    def _resolve_catalog(self) -> tuple[dict[str, _TableSchema], _TableSchema]:
        """Every table's schema, and the one written to. A write needs the
        others to check its foreign keys."""
        schemas = self._db._load_schemas()
        if self._table_name not in schemas:
            raise ValueError(f"Unknown table: {self._table_name}")
        return schemas, schemas[self._table_name]

    def _resolve(self) -> _TableSchema:
        return self._resolve_catalog()[1]

    def _require_select(self, method: str) -> tuple[str, ...]:
        """Check the select's shape, which needs no disk read."""
        if self._select is None:
            raise ValueError(
                f"{method}() requires .select(...); "
                "pass .select('*') to return all columns"
            )
        if not self._select:
            raise ValueError(
                "select() requires at least one column (or '*')"
            )
        for col in self._select:
            if not isinstance(col, str):
                raise TypeError("Column names must be str")
        if "*" in self._select and len(self._select) > 1:
            raise ValueError(
                "select('*') cannot be combined with other columns"
            )
        return self._select

    def _resolve_select(
        self, columns: dict[str, ColumnDef], method: str = "all"
    ) -> tuple[str, ...]:
        selected = self._require_select(method)
        if selected == ("*",):
            return tuple(columns)
        seen: set[str] = set()
        for col in selected:
            if col not in columns:
                raise unknown_column(col, columns)
            if col in seen:
                raise ValueError(f"Duplicate column in select(): {col}")
            seen.add(col)
        return selected

    @property
    def _grouped(self) -> bool:
        return bool(self._group_by or self._aggregates)

    def _require_having_grouped(self) -> None:
        if self._having and not self._grouped:
            raise ValueError("having() requires group_by() or aggregate()")

    def _output_columns(
        self, columns: dict[str, ColumnDef]
    ) -> dict[str, ColumnDef]:
        """The columns that select, having and order_by can name: every
        column read, or in a grouped query the group key and the aggregates.
        A column that is neither holds many values within one group."""
        self._require_having_grouped()
        if not self._grouped:
            return columns
        for col in self._group_by:
            if col not in columns:
                raise unknown_column(col, columns)
        for name, agg in self._aggregates:
            if name in self._group_by:
                raise ValueError(
                    f"Aggregate name {name!r} collides with group_by() column"
                )
            if agg.column != "*" and agg.column not in columns:
                raise unknown_column(agg.column, columns)
        output = grouped_columns(columns, self._group_by, self._aggregates)
        names = (
            *(self._select or ()),
            *condition_columns(self._having),
            *(col for col, _, _ in self._order_by),
        )
        for name in names:
            if isinstance(name, str) and name in columns and name not in output:
                raise ValueError(
                    f"Column {name!r} must appear in group_by() or be used "
                    f"in aggregate()"
                )
        return output

    def _require_mutable(self) -> None:
        if isinstance(self._table, QueryTable):
            raise ValueError(f"{self._table.name} is a query; a write needs a table")
        if self._table in SYSTEM_TABLES:
            raise ValueError(f"Cannot modify {self._table} directly")

    def _require_no_read_clauses(self, method: str, *, joins: bool = False) -> None:
        """Refuse the clauses a write or a count has no use for. A count
        passes joins=True, since it can count joined rows."""
        if self._joins and not joins:
            raise ValueError(f"{method}() cannot be used with .join(...)")
        if self._group_by:
            raise ValueError(f"{method}() cannot be used with .group_by(...)")
        if self._aggregates:
            raise ValueError(f"{method}() cannot be used with .aggregate(...)")
        if self._having:
            raise ValueError(f"{method}() cannot be used with .having(...)")
        if self._select is not None:
            raise ValueError(f"{method}() cannot be used with .select(...)")
        if self._order_by:
            raise ValueError(
                f"{method}() cannot be used with .order_by(...)"
            )
        if self._limit is not None:
            raise ValueError(f"{method}() cannot be used with .limit(...)")
        if self._offset is not None:
            raise ValueError(f"{method}() cannot be used with .offset(...)")

    def _validate_update_values(
        self, schema: _TableSchema, values: dict[str, Any]
    ) -> tuple[dict[str, CellValue | None], list[_SeenKeys]]:
        """The checked values, and the keys that they could make repeat."""
        normalized = self._db._validate(schema.columns, values)
        keys = [
            key
            for key in schema.fresh_keys()
            if any(col in normalized for col in key.columns)
        ]
        return normalized, keys

    def _require_one_column(self) -> None:
        if self._select is None or len(self._select) != 1 or "*" in self._select:
            raise ValueError(
                'A query inside a condition selects one column, as in .select("id")'
            )

    def _subquery_planner(self) -> Callable[[str, str, ColumnType, Query], Subquery]:
        """A function that plans the queries inside this one's conditions."""
        numbers = itertools.count(1)

        def plan_query(
            column: str, op: str, col_type: ColumnType, inner: Query
        ) -> Subquery:
            inner._require_one_column()
            self._require_same_database(inner)
            plan = inner._plan_read("select")
            [(name, found)] = plan.columns.items()
            if not comparable(col_type.name, found.col_type.name):
                raise TypeError(
                    f"{column} is {col_type.name} and the query's {name} is "
                    f"{found.col_type.name}"
                )
            if op == "not in" and found.nullable:
                grouped = name in dict(inner._aggregates)
                clause = "having" if grouped else "where"
                raise ValueError(
                    f"{column} 'not in' a query whose {name} can be NULL: one NULL "
                    f"and no row would match. Add .{clause}({name!r}, 'is not', None) "
                    f"to that query"
                )
            return Subquery(plan, next(numbers), column, op)

        return plan_query

    def _plan_read(
        self, method: str, *, limit_override: int | None = None
    ) -> Project:
        source, joins = self._resolve_sources()
        self._require_qualified()
        columns = joined_columns(source, joins)
        plan_query = self._subquery_planner()
        filters = check_conditions(self._filters, columns, plan_query)
        output = self._output_columns(columns)
        having = check_conditions(self._having, output, plan_query)
        selected = self._resolve_select(output, method)
        order_terms = self._validate_order_by(output)
        limit_val = self._validate_bound("limit", self._limit)
        offset_val = self._validate_bound("offset", self._offset)
        if limit_override is not None:
            limit_val = (
                limit_override
                if limit_val is None
                else min(limit_val, limit_override)
            )
        return build_plan(
            source=source,
            selected=selected,
            filters=filters,
            order_by=order_terms,
            offset=offset_val,
            limit=limit_val,
            joins=joins,
            group_by=self._group_by,
            aggregates=self._aggregates,
            having=having,
        )

    def _plan_count(self, method: str) -> PlanNode:
        self._require_no_read_clauses(method, joins=True)
        source, joins = self._resolve_sources()
        self._require_qualified()
        columns = joined_columns(source, joins)
        filters = check_conditions(self._filters, columns, self._subquery_planner())
        return build_count_plan(
            source=source,
            filters=filters,
            joins=joins,
        )

    def insert(self, /, **values: Any) -> Row:
        self._require_mutable()
        self._require_no_read_clauses("insert")
        if self._filters:
            raise ValueError("insert() cannot be used with .where(...)")
        schemas, schema = self._resolve_catalog()
        row = self._db._prepare_row(schema, values)
        [row] = self._db._check_and_fill(schemas, self._table_name, [row])
        append_csv_rows(self._table_path(), [_encode_row(schema.columns, row)])
        return row

    def insert_many(self, rows: Iterable[dict[str, Any]]) -> int:
        self._require_mutable()
        self._require_no_read_clauses("insert_many")
        if self._filters:
            raise ValueError(
                "insert_many() cannot be used with .where(...)"
            )
        if isinstance(rows, (str, bytes, dict)):
            raise TypeError("rows must be an iterable of row dicts")
        schemas, schema = self._resolve_catalog()
        prepared: list[Row] = []
        for raw in rows:
            if not isinstance(raw, dict):
                raise TypeError("Each row must be a dict")
            prepared.append(self._db._prepare_row(schema, raw))
        if not prepared:
            return 0
        prepared = self._db._check_and_fill(schemas, self._table_name, prepared)
        append_csv_rows(
            self._table_path(),
            (_encode_row(schema.columns, row) for row in prepared),
        )
        return len(prepared)

    def copy_from_csv(self, path: str | Path) -> int:
        """Bulk-load rows from a CSV file using PostgreSQL COPY ... CSV rules."""
        self._require_mutable()
        self._require_no_read_clauses("copy_from_csv")
        if self._filters:
            raise ValueError(
                "copy_from_csv() cannot be used with .where(...)"
            )
        if not isinstance(path, (str, Path)):
            raise TypeError("path must be str or Path")
        csv_path = Path(path)
        schema = self._resolve()
        with open(csv_path, newline="", encoding="utf-8") as f:
            parsed = read_csv_import(f, csv_path.name, schema.columns)
        return self.insert_many(parsed)

    def all(self) -> list[Row]:
        plan = self._plan_read("all")
        return execute_plan(plan)

    def first(self) -> Row | None:
        """Return the first row produced by the plan (LIMIT 1), or None."""
        plan = self._plan_read("first", limit_override=1)
        rows = execute_plan(plan)
        return rows[0] if rows else None

    def count(self) -> int:
        plan = self._plan_count("count")
        [row] = execute_plan(plan)
        count = row["count"]
        assert isinstance(count, int)
        return count

    def explain(
        self, *, analyze: bool = False, count: bool = False
    ) -> str:
        """Format the query plan, after running and timing it if analyze=True.

        Without analyze, no table's own file is opened."""
        plan = (
            self._plan_count("explain(count=True)")
            if count
            else self._plan_read("explain")
        )
        if analyze:
            plan = wrap_analyze(plan)
            execute_plan(plan)
        return format_plan(plan)

    def update(self, /, **values: Any) -> int:
        self._require_mutable()
        self._require_no_read_clauses("update")
        if not self._filters:
            raise ValueError(
                "update() requires at least one .where(...); "
                "use .update_all(...) to update every row"
            )
        if not values:
            raise ValueError("update() requires at least one column value")
        schemas, schema = self._resolve_catalog()
        filters = check_conditions(
            self._filters, schema.columns, self._subquery_planner()
        )
        normalized, keys = self._validate_update_values(schema, values)
        return self._db._update_or_delete(
            schemas,
            self._table_name,
            row_test(filters, schema.columns, subqueries_in(filters)),
            normalized,
            keys,
        )

    def update_all(self, /, **values: Any) -> int:
        self._require_mutable()
        self._require_no_read_clauses("update_all")
        if self._filters:
            raise ValueError(
                "update_all() cannot be used with .where(...); "
                "use .update(...) instead"
            )
        if not values:
            raise ValueError(
                "update_all() requires at least one column value"
            )
        schemas, schema = self._resolve_catalog()
        normalized, keys = self._validate_update_values(schema, values)
        return self._db._update_or_delete(
            schemas,
            self._table_name,
            lambda _row: True,
            normalized,
            keys,
        )

    def delete(self) -> int:
        self._require_mutable()
        self._require_no_read_clauses("delete")
        if not self._filters:
            raise ValueError(
                "delete() requires at least one .where(...); "
                "use .delete_all() to delete every row"
            )
        schemas, schema = self._resolve_catalog()
        filters = check_conditions(
            self._filters, schema.columns, self._subquery_planner()
        )
        return self._db._update_or_delete(
            schemas,
            self._table_name,
            row_test(filters, schema.columns, subqueries_in(filters)),
        )

    def delete_all(self) -> int:
        self._require_mutable()
        self._require_no_read_clauses("delete_all")
        if self._filters:
            raise ValueError(
                "delete_all() cannot be used with .where(...); "
                "use .delete() instead"
            )
        schemas, _schema = self._resolve_catalog()
        return self._db._update_or_delete(
            schemas, self._table_name, lambda _row: True
        )


class BIDBMS:
    def __init__(self, data_dir: str | Path) -> None:
        self.data_dir = Path(data_dir)

    def _load_schemas(self) -> dict[str, _TableSchema]:
        columns: dict[str, dict[str, ColumnDef]] = {}
        for row in self._scan(
            self.data_dir / f"{STRUCTURE}.csv", STRUCTURE_COLUMNS
        ):
            table_name = row["table"]
            col_name = row["column"]
            type_name = row["type"]
            nullable = row["nullable"]
            default_raw = row["default"]
            assert isinstance(table_name, str)
            assert isinstance(col_name, str)
            assert isinstance(type_name, str)
            assert isinstance(nullable, bool)
            assert default_raw is None or isinstance(default_raw, str)
            col_type = resolve_type(type_name)
            seq_name, has_static, static_val = _parse_default(
                default_raw, col_type, nullable
            )
            table_columns = columns.setdefault(table_name, {})
            table_columns[col_name] = ColumnDef(
                col_type=col_type,
                nullable=nullable,
                sequence_default=seq_name,
                has_static_default=has_static,
                static_default=static_val,
            )
        constraints: dict[str, dict[int, list[Row]]] = {}
        for row in self._scan(self.data_dir / f"{KEYS}.csv", KEYS_COLUMNS):
            table_name = row["table"]
            constraint_num = row["constraint"]
            assert isinstance(table_name, str)
            assert isinstance(constraint_num, int)
            table_constraints = constraints.setdefault(table_name, {})
            table_constraints.setdefault(constraint_num, []).append(row)
        schemas = dict(SYSTEM_TABLES)
        for table, cols in columns.items():
            primary_key: tuple[str, ...] = ()
            unique: list[tuple[str, ...]] = []
            foreign_keys: list[_ForeignKey] = []
            for _, key_rows in sorted(constraints[table].items()):
                key_rows.sort(key=lambda r: int(r["position"]))  # type: ignore[arg-type]
                key = tuple(str(r["column"]) for r in key_rows)
                first = key_rows[0]
                if first["kind"] == "primary":
                    primary_key = key
                elif first["kind"] == "unique":
                    unique.append(key)
                else:
                    foreign_keys.append(
                        _ForeignKey(
                            key[0],
                            str(first["ref_table"]),
                            str(first["ref_column"]),
                        )
                    )
            schemas[table] = _TableSchema(
                columns=cols,
                primary_key=primary_key,
                unique=tuple(unique),
                foreign_keys=tuple(foreign_keys),
            )
        return schemas

    def _validate(
        self, columns: dict[str, ColumnDef], values: dict[str, Any]
    ) -> dict[str, CellValue | None]:
        normalized: dict[str, CellValue | None] = {}
        for col, val in values.items():
            if col not in columns:
                raise unknown_column(col, columns)
            col_def = columns[col]
            if val is None:
                if not col_def.nullable:
                    raise IntegrityError(f"NOT NULL constraint failed: {col}")
                normalized[col] = None
            else:
                normalized[col] = validate_value(col, col_def.col_type, val)
        return normalized

    def _prepare_row(
        self,
        schema: _TableSchema,
        values: dict[str, Any],
    ) -> Row:
        normalized = self._validate(schema.columns, values)
        missing = [
            c
            for c, col_def in schema.columns.items()
            if c not in normalized
            and col_def.sequence_default is None
            and not col_def.has_static_default
        ]
        if missing:
            raise ValueError(f"Missing columns: {missing}")
        row: Row = {}
        for col, col_def in schema.columns.items():
            if col in normalized:
                row[col] = normalized[col]
            elif col_def.has_static_default:
                row[col] = col_def.static_default
        return row

    def _check_and_fill(
        self,
        schemas: dict[str, _TableSchema],
        table: str,
        rows: list[Row],
    ) -> list[Row]:
        """Check the new rows' keys and fill the columns left to a sequence.

        The counter is saved before the rows, so a crash leaves a gap, not a repeat."""
        schema = schemas[table]
        keys = schema.fresh_keys()
        for row in rows:
            for key in keys:
                # A key left to a sequence is made unique by how it is filled.
                if all(col in row for col in key.columns):
                    key.add(row)
        fills = self._sequence_fills(schema, rows)
        for row in rows:
            for fill in fills:
                fill.skip(row)
        keys = [key for key in keys if key.values]
        if keys or fills:
            for existing in self._scan(self.data_dir / f"{table}.csv", schema.columns):
                for key in keys:
                    key.check(existing)
                for fill in fills:
                    fill.skip(existing)
        filled: list[Row] = []
        for row in rows:
            for fill in fills:
                fill.fill(row)
            filled.append({col: row[col] for col in schema.columns})
        self._check_referenced(schemas, table, filled)
        for fill in fills:
            if fill.next_free[fill.sequence] != fill.first:
                last_value = fill.next_free[fill.sequence] - 1
                self._write_sequence(fill.sequence, last_value, True)
        return filled

    def _sequence_fills(
        self, schema: _TableSchema, rows: list[Row]
    ) -> list[_SequenceFill]:
        """One for each column that some row leaves to its sequence."""
        next_free: dict[str, int] = {}
        fills: list[_SequenceFill] = []
        for col, col_def in schema.columns.items():
            sequence = col_def.sequence_default
            if sequence is None or all(col in row for row in rows):
                continue
            if sequence not in next_free:
                last_value, is_called = self._read_sequence(sequence)
                next_free[sequence] = last_value + 1 if is_called else last_value
            fills.append(_SequenceFill(col, sequence, next_free))
        return fills

    def _check_referenced(
        self,
        schemas: dict[str, _TableSchema],
        table: str,
        rows: list[Row],
    ) -> None:
        """Refuse a foreign key value that is no row's primary key in the
        referenced table. A NULL points at no row, so it is not checked."""
        for fk in schemas[table].foreign_keys:
            wanted = {
                row[fk.column] for row in rows if row.get(fk.column) is not None
            }
            if not wanted:
                continue
            ref_schema = schemas[fk.ref_table]
            for existing in self._scan(
                self.data_dir / f"{fk.ref_table}.csv", ref_schema.columns
            ):
                wanted.discard(existing[fk.ref_column])
                if not wanted:
                    break
            for row in rows:
                if row.get(fk.column) in wanted:
                    raise IntegrityError(
                        f"Foreign key constraint failed: {table}.{fk.column}="
                        f"{row[fk.column]!r} has no row in {fk.ref_table}"
                    )

    def _check_referencing(
        self,
        schemas: dict[str, _TableSchema],
        table: str,
        released: set[CellValue | None],
    ) -> None:
        """Refuse to take away the released primary keys while a foreign key in
        another table still holds one."""
        if not released:
            return
        for ref_table, schema in schemas.items():
            for fk in schema.foreign_keys:
                if fk.ref_table != table:
                    continue
                for row in self._scan(
                    self.data_dir / f"{ref_table}.csv", schema.columns
                ):
                    if row[fk.column] in released:
                        raise IntegrityError(
                            f"Foreign key constraint failed: {ref_table}."
                            f"{fk.column}={row[fk.column]!r} still points at "
                            f"a row in {table}"
                        )

    def _update_or_delete(
        self,
        schemas: dict[str, _TableSchema],
        table: str,
        matches: Callable[[Row], bool],
        updates: dict[str, CellValue | None] | None = None,
        keys: Iterable[_SeenKeys] = (),
    ) -> int:
        """Rewrite a table with its matching rows updated, or deleted when
        updates is None. A refused write leaves the table as it was."""
        schema = schemas[table]
        referenced = any(
            fk.ref_table == table
            for other in schemas.values()
            for fk in other.foreign_keys
        )
        released: set[CellValue | None] = set()

        def on_change(old: Row, new: Row | None) -> None:
            # a foreign key only ever points at a single-column primary key
            [key] = schema.primary_key
            if new is None or new[key] != old[key]:
                released.add(old[key])

        def before_replace(count: int) -> None:
            if count and updates:
                self._check_referenced(schemas, table, [updates])
            self._check_referencing(schemas, table, released)

        return self._rewrite(
            table,
            self.data_dir / f"{table}.csv",
            schema.columns,
            matches,
            updates,
            keys,
            on_change if referenced else None,
            before_replace,
        )

    def _read_sequence(self, name: str) -> tuple[int, bool]:
        for row in self._scan(
            self.data_dir / f"{SEQUENCES}.csv", SEQUENCE_COLUMNS
        ):
            if row["name"] == name:
                last_value = row["last_value"]
                is_called = row["is_called"]
                assert isinstance(last_value, int)
                assert isinstance(is_called, bool)
                return last_value, is_called
        raise ValueError(f"Unknown sequence: {name}")

    def _write_sequence(
        self, name: str, last_value: int, is_called: bool
    ) -> None:
        self._rewrite(
            SEQUENCES,
            self.data_dir / f"{SEQUENCES}.csv",
            SEQUENCE_COLUMNS,
            lambda row: row["name"] == name,
            {
                "last_value": last_value,
                "is_called": is_called,
            },
        )

    def _scan(
        self, path: Path, columns: dict[str, ColumnDef]
    ) -> Iterator[Row]:
        specs = tuple(enumerate(columns.items()))
        with open(path, newline="", encoding="utf-8") as f:
            for raw in open_csv_rows(f, path.name, columns):
                yield {
                    col: parse_csv_cell(col, col_def, raw[idx])
                    for idx, (col, col_def) in specs
                }

    def _rewrite(
        self,
        table: str,
        path: Path,
        columns: dict[str, ColumnDef],
        matches: Callable[[Row], bool],
        updates: dict[str, CellValue | None] | None = None,
        keys: Iterable[_SeenKeys] = (),
        on_change: Callable[[Row, Row | None], None] | None = None,
        before_replace: Callable[[int], None] | None = None,
    ) -> int:
        """Write the table to a new file and put it in the table's place.

        before_replace runs once the new file is whole, and stops it by raising."""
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
                write_csv_row(out, columns)
                for old in self._scan(path, columns):
                    row = old
                    if matches(old):
                        count += 1
                        changed = None if updates is None else {**old, **updates}
                        if on_change is not None:
                            on_change(old, changed)
                        if changed is None:
                            continue
                        row = changed
                    for key in keys:
                        key.add(row)
                    write_csv_row(out, _encode_row(columns, row))
                out.flush()
            if before_replace is not None:
                before_replace(count)
            shutil.copymode(path, tmp_path)
            os.replace(tmp_path, path)
        except BaseException:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
            raise
        return count

    def _ensure_catalog(self) -> None:
        structure = self.data_dir / f"{STRUCTURE}.csv"
        if structure.exists():
            return
        self.data_dir.mkdir(parents=True, exist_ok=True)
        # _structure.csv last: its existence marks a finished catalog.
        for name, columns in (
            (KEYS, KEYS_COLUMNS),
            (SEQUENCES, SEQUENCE_COLUMNS),
            (STRUCTURE, STRUCTURE_COLUMNS),
        ):
            with open(
                self.data_dir / f"{name}.csv",
                "w",
                newline="",
                encoding="utf-8",
            ) as f:
                write_csv_row(f, columns)

    def create_sequence(self, name: str, *, start: int = 1) -> Sequence:
        _validate_name("sequence", name)
        TYPES["int"].validate(start)
        self._ensure_catalog()
        path = self.data_dir / f"{SEQUENCES}.csv"
        if any(row["name"] == name for row in self._scan(path, SEQUENCE_COLUMNS)):
            raise ValueError(f"Sequence already exists: {name}")
        append_csv_rows(
            path,
            [[name, TYPES["int"].to_csv(start), TYPES["bool"].to_csv(False)]],
        )
        return Sequence(self, name)

    def sequence(self, name: str) -> Sequence:
        return Sequence(self, name)

    def create_table(
        self,
        table: str,
        columns: dict[str, str | Column],
        *,
        primary_key: str | tuple[str, ...],
        unique: list[str | tuple[str, ...]] | None = None,
        foreign_keys: dict[str, tuple[str, str]] | None = None,
    ) -> None:
        _validate_name("table", table)
        if not columns:
            raise ValueError("A table needs at least one column")
        resolved = _resolve_columns(columns)
        pk_cols = _normalize_key("primary_key", primary_key, resolved)
        unique_cols = _normalize_unique(unique, resolved)
        # A sequence always makes a new key, so on its own it lets a row repeat.
        filled_pk = (
            len(pk_cols) == 1
            and resolved[pk_cols[0]].sequence_default is not None
        )
        data_unique = [cols for cols in unique_cols if pk_cols[0] not in cols]
        if filled_pk and not data_unique:
            raise ValueError(
                "A primary key filled from a sequence does not keep the data "
                f"unique; declare unique=[...] on columns other than "
                f"{pk_cols[0]} that make a row distinct"
            )

        self._ensure_catalog()
        schemas = self._load_schemas()
        if table in schemas:
            raise ValueError(f"Table already exists: {table}")
        fks = _resolve_foreign_keys(foreign_keys, resolved, schemas)
        known = {
            row["name"]
            for row in self._scan(
                self.data_dir / f"{SEQUENCES}.csv", SEQUENCE_COLUMNS
            )
        }
        for col_def in resolved.values():
            if (
                col_def.sequence_default is not None
                and col_def.sequence_default not in known
            ):
                raise ValueError(
                    f"Unknown sequence: {col_def.sequence_default}"
                )
        path = self.data_dir / f"{table}.csv"
        with open(path, "x", newline="", encoding="utf-8") as f:
            write_csv_row(f, resolved)
        append_csv_rows(
            self.data_dir / f"{STRUCTURE}.csv",
            (
                [
                    table,
                    col,
                    col_def.col_type.name,
                    TYPES["bool"].to_csv(col_def.nullable),
                    _format_default(col_def),
                ]
                for col, col_def in resolved.items()
            ),
        )
        table_keys: list[tuple[str, tuple[str, ...], _ForeignKey | None]] = [
            ("primary", pk_cols, None),
            *(("unique", cols, None) for cols in unique_cols),
            *(("foreign", (fk.column,), fk) for fk in fks),
        ]
        append_csv_rows(
            self.data_dir / f"{KEYS}.csv",
            (
                [
                    table,
                    str(number),
                    kind,
                    str(position),
                    col,
                    fk.ref_table if fk else None,
                    fk.ref_column if fk else None,
                ]
                for number, (kind, key, fk) in enumerate(table_keys, start=1)
                for position, col in enumerate(key, start=1)
            ),
        )

    def table(self, table: str | QueryTable) -> Query:
        return Query(self, table)
