"""A CSV-backed database engine with strict types, keys, sequences, and a planner."""

from __future__ import annotations

import keyword
import os
import re
import shutil
import tempfile
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from .aggregates import Aggregate, NamedAggregates
from .executor import (
    DIRECTIONS,
    DISTINCT_OPERATORS,
    NULL_OPERATORS,
    NULLS_ORDERS,
    PATTERN_OPERATORS,
    SET_OPERATORS,
    Join,
    OrderTerm,
    PlanNode,
    Predicate,
    Row,
    build_count_plan,
    build_plan,
    execute_plan,
    format_plan,
    grouped_columns,
    joined_columns,
    prepare_checks,
    row_matches,
    validate_filter_shape,
    validate_filters,
    wrap_analyze,
)
from .types import (
    TYPES,
    CellValue,
    ColumnDef,
    ColumnType,
    encode_csv_cell,
    open_csv_rows,
    parse_csv_cell,
    read_csv_import,
    resolve_type,
    validate_value,
    write_csv_row,
    write_csv_rows,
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
# A column default in _structure.csv is NULL (empty cell = no default),
# literal "null" (default is NULL), nextval(<sequence>), a SQL single-quoted
# string literal for text columns ('' for empty string, 'null' for "null"),
# or the type's canonical CSV value for all other types.
NEXTVAL = re.compile(r"nextval\(([a-z][a-z0-9_]*)\)")
# One row per column of each key: a table's primary key is constraint 1,
# kind "primary", each unique rule after it is kind "unique", and each
# foreign key after those is kind "foreign". Only a foreign key fills
# ref_table and ref_column, the primary key it points at.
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


class IntegrityError(ValueError):
    """Raised when a write violates a primary key, unique, NOT NULL, or
    foreign key constraint."""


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
    """Check each foreign key against the tables that exist.

    It points at the primary key of a table made before this one, and the
    two columns share a type, so a value in one can be a value in the other.
    """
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


def _key_values(
    row: Row, cols: tuple[str, ...]
) -> tuple[CellValue | None, ...]:
    return tuple(row[col] for col in cols)


def _format_key(
    cols: tuple[str, ...], values: tuple[CellValue | None, ...]
) -> str:
    return ", ".join(f"{col}={val!r}" for col, val in zip(cols, values))


@dataclass(frozen=True)
class Sequence:
    """A named counter in _sequences.csv. No table owns it, and it is
    never a key. A column uses one only as its default."""

    _db: BIDBMS = field(repr=False)
    _name: str

    def next(self) -> int:
        """Advance the counter and return its next value.

        The bare counter: it does not look at any table, so after a
        set() back it can return a value a row already holds.
        """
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
class Query:
    """An immutable query that starts from one table and can join more."""

    _db: BIDBMS = field(repr=False)
    _table: str
    # kind ("inner", "left", or "full"), the table, and the two columns to compare
    _joins: tuple[tuple[str, Any, Any], ...] = ()
    _filters: tuple[tuple[str, str, Any], ...] = ()
    _select: tuple[str, ...] | None = None
    _order_by: tuple[tuple[str, str, str], ...] = ()
    _limit: int | None = None
    _offset: int | None = None
    _group_by: tuple[str, ...] = ()
    _aggregates: NamedAggregates = ()
    _having: tuple[tuple[str, str, Any], ...] = ()

    def _table_path(self) -> Path:
        return self._db.data_dir / f"{self._table}.csv"

    def join(self, table: str, *, on: tuple[str, str]) -> Query:
        """Add a table with an inner join: a row for each pair of rows whose
        two columns are equal, e.g. .join("books", on=("loans.book_id",
        "books.id")). From here every column is named table.column."""
        return replace(self, _joins=self._joins + (("inner", table, on),))

    def left_join(self, table: str, *, on: tuple[str, str]) -> Query:
        """Add a table with a left join: an inner join that also keeps each
        row so far that matched nothing, with NULL in the new table's
        columns."""
        return replace(self, _joins=self._joins + (("left", table, on),))

    def full_join(self, table: str, *, on: tuple[str, str]) -> Query:
        """Add a table with a full outer join: keeps matched pairs, unmatched
        rows from the left (with NULL on the right), and unmatched rows from
        the right (with NULL on the left)."""
        return replace(self, _joins=self._joins + (("full", table, on),))

    def select(self, *columns: str) -> Query:
        return replace(self, _select=columns)

    def where(self, column: str, op: str, value: Any) -> Query:
        stored = (
            tuple(value)
            if isinstance(value, (list, set, frozenset))
            else value
        )
        return replace(
            self, _filters=self._filters + ((column, op, stored),)
        )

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

    def having(self, column: str, op: str, value: Any) -> Query:
        """Add a filter on the grouped rows, as where() filters the rows
        read: it names the group key or an aggregate, e.g.
        .having("book_count", ">=", 2)."""
        stored = (
            tuple(value)
            if isinstance(value, (list, set, frozenset))
            else value
        )
        return replace(
            self, _having=self._having + ((column, op, stored),)
        )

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
                raise ValueError(f"Unknown column: {col}")
        return normalized

    def _validate_bound(self, name: str, value: int | None) -> int | None:
        if value is None:
            return None
        if type(value) is not int:
            raise TypeError(f"{name}() requires a non-negative int")
        if value < 0:
            raise ValueError(f"{name}() requires a non-negative int")
        return value

    @staticmethod
    def _format_sql_predicates(
        predicates: tuple[tuple[str, str, Any], ...],
        params: list[Any],
        expr_map: dict[str, str] | None = None,
    ) -> str:
        clauses: list[str] = []
        for col, raw_op, val in predicates:
            op = validate_filter_shape(col, raw_op, val)
            lhs = expr_map.get(col, col) if expr_map else col
            if op in NULL_OPERATORS:
                clauses.append(
                    f"{lhs} IS NULL" if op == "is" else f"{lhs} IS NOT NULL"
                )
            elif op in DISTINCT_OPERATORS:
                clauses.append(f"{lhs} {op.upper()} ?")
                params.append(val)
            elif op in SET_OPERATORS:
                if not val:
                    clauses.append("1 = 0" if op == "in" else "1 = 1")
                else:
                    marks = ", ".join("?" for _ in val)
                    clauses.append(f"{lhs} {op.upper()} ({marks})")
                    params.extend(val)
            elif op in PATTERN_OPERATORS:
                clauses.append(f"{lhs} {op.upper()} ?")
                params.append(val)
            else:
                clauses.append(f"{lhs} {op} ?")
                params.append(val)
        return " AND ".join(clauses)

    def sql(self, *, count: bool = False) -> tuple[str, list[Any]]:
        """Format this query as a SELECT and its parameters, for reading.

        Like .all(), it needs .select(...) unless count=True. Nothing runs
        the result. Table and column names are written as given, not checked
        against _structure.csv or quoted, so a name that is an SQL keyword,
        such as table or order, makes SQL that PostgreSQL and SQLite reject.
        """
        join_words = {
            "inner": "JOIN",
            "left": "LEFT JOIN",
            "full": "FULL OUTER JOIN",
        }
        source = self._table
        for kind, table, (left, right) in self._validate_joins_shape():
            word = join_words[kind]
            source += f" {word} {table} ON {left} = {right}"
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

        params: list[Any] = []
        if self._filters:
            parts.append(
                "WHERE " + self._format_sql_predicates(self._filters, params)
            )
        if self._group_by:
            parts.append("GROUP BY " + ", ".join(self._group_by))
        if self._having:
            parts.append(
                "HAVING "
                + self._format_sql_predicates(self._having, params, agg_exprs)
            )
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

    def _validate_joins_shape(self) -> tuple[tuple[str, str, tuple[str, str]], ...]:
        """Check each join's shape, which needs no disk read."""
        for _kind, table, on in self._joins:
            if not isinstance(table, str):
                raise TypeError("join() table name must be str")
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

    def _resolve_joins(self, schemas: dict[str, _TableSchema]) -> tuple[Join, ...]:
        """Check each join against the tables that exist, in the order given.

        A table is in a query once, so there are no self-joins. Each join
        compares one column of its own table with one column of a table
        already in the query, and the two share a type.
        """
        in_query = [self._table]
        joins: list[Join] = []
        for kind, table, on in self._validate_joins_shape():
            if table not in schemas:
                raise ValueError(f"Unknown table: {table}")
            if table in in_query:
                raise ValueError(f"Table is already in the query: {table}")
            first, second = (name.partition(".")[0] for name in on)
            if first == table and second in in_query:
                inner_col, outer_col = on
            elif second == table and first in in_query:
                outer_col, inner_col = on
            else:
                raise ValueError(
                    f"on must compare a column of {table} with a column of "
                    f"a table already in the query, each named table.column: "
                    f"{on[0]} = {on[1]}"
                )
            types: list[str] = []
            for name in (outer_col, inner_col):
                owner, _, col = name.partition(".")
                if col not in schemas[owner].columns:
                    raise ValueError(f"Unknown column: {name}")
                types.append(schemas[owner].columns[col].col_type.name)
            if types[0] != types[1]:
                raise TypeError(
                    f"Join columns differ in type: {outer_col} is {types[0]} "
                    f"and {inner_col} is {types[1]}"
                )
            joins.append(
                Join(
                    kind,
                    self._db.data_dir / f"{table}.csv",
                    table,
                    schemas[table].columns,
                    outer_col,
                    inner_col,
                )
            )
            in_query.append(table)
        return tuple(joins)

    def _require_qualified(self) -> None:
        """In a join every table column is named table.column, since two tables
        can share a column name. Named aggregate outputs stay bare."""
        if not self._joins:
            return
        agg_names = dict(self._aggregates)
        input_names = (
            *(col for col, _, _ in self._filters),
            *self._group_by,
            *(agg.column for _, agg in self._aggregates if agg.column != "*"),
        )
        post_names = (
            *(self._select or ()),
            *(col for col, _, _ in self._having),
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
        """Every table's schema, and this query's. A write needs the others
        to check its foreign keys, and a join needs the tables it adds."""
        schemas = self._db._load_schemas()
        if self._table not in schemas:
            raise ValueError(f"Unknown table: {self._table}")
        return schemas, schemas[self._table]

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
                raise ValueError(f"Unknown column: {col}")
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
                raise ValueError(f"Unknown column: {col}")
        for name, agg in self._aggregates:
            if name in self._group_by:
                raise ValueError(
                    f"Aggregate name {name!r} collides with group_by() column"
                )
            if agg.column != "*" and agg.column not in columns:
                raise ValueError(f"Unknown column: {agg.column}")
        output = grouped_columns(columns, self._group_by, self._aggregates)
        names = (
            *(self._select or ()),
            *(col for col, _, _ in self._having),
            *(col for col, _, _ in self._order_by),
        )
        for name in names:
            if isinstance(name, str) and name in columns and name not in output:
                raise ValueError(
                    f"Column {name!r} must appear in group_by() or be used "
                    f"in aggregate()"
                )
        return output

    def _validate_filters(
        self, columns: dict[str, ColumnDef]
    ) -> tuple[Predicate, ...]:
        return validate_filters(columns, self._filters)

    def _require_mutable(self) -> None:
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
    ) -> tuple[
        dict[str, CellValue | None], tuple[tuple[str, tuple[str, ...]], ...]
    ]:
        normalized = self._db._validate(schema.columns, values)
        all_keys = (
            ("primary key", schema.primary_key),
            *(("unique key", cols) for cols in schema.unique),
        )
        key_checks = tuple(
            (label, cols)
            for label, cols in all_keys
            if any(col in normalized for col in cols)
        )
        return normalized, key_checks

    def _plan_read(
        self, method: str, *, limit_override: int | None = None
    ) -> PlanNode:
        schemas, schema = self._resolve_catalog()
        joins = self._resolve_joins(schemas)
        self._require_qualified()
        columns = joined_columns(self._table, schema.columns, joins)
        filters = self._validate_filters(columns)
        output = self._output_columns(columns)
        having = validate_filters(output, self._having)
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
            path=self._table_path(),
            table=self._table,
            columns=schema.columns,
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
        schemas, schema = self._resolve_catalog()
        joins = self._resolve_joins(schemas)
        self._require_qualified()
        columns = joined_columns(self._table, schema.columns, joins)
        filters = self._validate_filters(columns)
        return build_count_plan(
            path=self._table_path(),
            table=self._table,
            columns=schema.columns,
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
        [row] = self._db._check_and_fill(schemas, self._table, [row])
        with open(
            self._table_path(), "a", newline="", encoding="utf-8"
        ) as f:
            write_csv_row(f, _encode_row(schema.columns, row))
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
        prepared = self._db._check_and_fill(schemas, self._table, prepared)
        with open(
            self._table_path(), "a", newline="", encoding="utf-8"
        ) as f:
            write_csv_rows(
                f, (_encode_row(schema.columns, row) for row in prepared)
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
        """Build and format the query plan (runs and times it if analyze=True).

        Without analyze, reads _structure.csv to validate and build the plan
        without opening the table CSV file.
        """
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
        filters = self._validate_filters(schema.columns)
        checks = prepare_checks(schema.columns, filters)
        normalized, key_checks = self._validate_update_values(schema, values)
        return self._db._update_or_delete(
            schemas,
            self._table,
            lambda row: row_matches(row, checks),
            normalized,
            key_checks,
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
        normalized, key_checks = self._validate_update_values(schema, values)
        return self._db._update_or_delete(
            schemas,
            self._table,
            lambda _row: True,
            normalized,
            key_checks,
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
        filters = self._validate_filters(schema.columns)
        checks = prepare_checks(schema.columns, filters)
        return self._db._update_or_delete(
            schemas, self._table, lambda row: row_matches(row, checks)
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
            schemas, self._table, lambda _row: True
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
                raise ValueError(f"Unknown column: {col}")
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
        """Check the new rows' keys and fill sequence defaults, reading the
        table once, then check their foreign keys and return the rows in
        column order.

        A sequence default hands out the next free number at or after its
        sequence's next candidate. The read that checks keys also collects
        the numbers its column already holds at or above that candidate, and
        filling skips those. Nothing is written until every check passes,
        and the sequence is written before rows are appended, so a crash in
        between leaves a gap, never a repeated number.
        """
        schema = schemas[table]
        path = self.data_dir / f"{table}.csv"
        checks: list[tuple[str, tuple[str, ...]]] = [
            ("primary key", schema.primary_key),
            *(("unique key", cols) for cols in schema.unique),
        ]
        # Keys whose columns are all given (including static defaults). A key
        # containing a sequence-filled column is unique by how filling picks.
        incoming: list[set[tuple[CellValue | None, ...]]] = [
            set() for _ in checks
        ]
        for row in rows:
            for idx, (label, cols) in enumerate(checks):
                if not all(col in row for col in cols):
                    continue
                key = _key_values(row, cols)
                if label == "unique key" and any(v is None for v in key):
                    continue
                if key in incoming[idx]:
                    raise IntegrityError(
                        f"Duplicate {label}: {_format_key(cols, key)}"
                    )
                incoming[idx].add(key)

        to_fill = [
            col
            for col, col_def in schema.columns.items()
            if col_def.sequence_default is not None
            and any(col not in r for r in rows)
        ]
        counters: dict[str, int] = {}
        for col in to_fill:
            seq = schema.columns[col].sequence_default
            assert seq is not None
            if seq not in counters:
                last_value, is_called = self._read_sequence(seq)
                counters[seq] = last_value + 1 if is_called else last_value
        # Numbers a default must skip: those supplied in this batch, and,
        # from the read below, those the table holds at or above the candidate.
        taken: dict[str, set[int]] = {
            col: {
                int(r[col])
                for r in rows
                if col in r and r[col] is not None
            }
            for col in to_fill
        }

        thresholds: list[tuple[str, int]] = []
        for col in to_fill:
            seq = schema.columns[col].sequence_default
            assert seq is not None
            thresholds.append((col, counters[seq]))
        if any(incoming) or to_fill:
            for existing in self._scan(path, schema.columns):
                for idx, (label, cols) in enumerate(checks):
                    if not incoming[idx]:
                        continue
                    key = _key_values(existing, cols)
                    if label == "unique key" and any(v is None for v in key):
                        continue
                    if key in incoming[idx]:
                        raise IntegrityError(
                            f"Duplicate {label}: {_format_key(cols, key)}"
                        )
                for col, candidate in thresholds:
                    existing_val = existing[col]
                    if existing_val is not None:
                        assert isinstance(existing_val, int)
                        if existing_val >= candidate:
                            taken[col].add(existing_val)

        last_assigned: dict[str, int] = {}
        filled: list[Row] = []
        for row in rows:
            row = dict(row)
            for col in to_fill:
                if col in row:
                    continue
                seq = schema.columns[col].sequence_default
                assert seq is not None
                value = counters[seq]
                while value in taken[col]:
                    value += 1
                TYPES["int"].validate(value)
                row[col] = value
                taken[col].add(value)
                last_assigned[seq] = value
                counters[seq] = value + 1
            filled.append({col: row[col] for col in schema.columns})
        self._check_referenced(schemas, table, filled)
        for seq, last_value in last_assigned.items():
            self._write_sequence(seq, last_value, True)
        return filled

    def _check_referenced(
        self,
        schemas: dict[str, _TableSchema],
        table: str,
        rows: list[Row],
    ) -> None:
        """Refuse a foreign key value that is no row's primary key in the
        referenced table, reading that table once.

        The rows are new rows, or the one set of values an update writes.
        A NULL foreign key points at no row, so it is not checked.
        """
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
        """Refuse to delete a row, or change its primary key, while a
        foreign key in a referencing table holds that key.

        released holds the primary keys the write takes away.
        """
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
        key_checks: tuple[tuple[str, tuple[str, ...]], ...] = (),
    ) -> int:
        """Rewrite a table with its matching rows updated, or deleted when
        updates is None, and refuse a change that breaks a foreign key.

        Both foreign key checks run after the new file is written and before
        it replaces the table, so a refused write changes nothing and a
        repeated key is reported before a broken foreign key.
        """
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
            key_checks,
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
        key_checks: tuple[tuple[str, tuple[str, ...]], ...] = (),
        on_change: Callable[[Row, Row | None], None] | None = None,
        before_replace: Callable[[int], None] | None = None,
    ) -> int:
        """Write the table to a new file and put it in the table's place.

        on_change is called with each matching row and the row that replaces
        it, None for a delete. before_replace is called with how many rows
        matched once the new file is whole; if it raises, the table is left
        as it was.
        """
        tmp_path: Path | None = None
        count = 0
        seen: list[set[tuple[CellValue | None, ...]]] = [
            set() for _ in key_checks
        ]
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
                for row in self._scan(path, columns):
                    if matches(row):
                        count += 1
                        changed = None if updates is None else {**row, **updates}
                        if on_change is not None:
                            on_change(row, changed)
                        if changed is None:
                            continue
                        row = changed
                    for idx, (label, cols) in enumerate(key_checks):
                        key = _key_values(row, cols)
                        if label == "unique key" and any(
                            v is None for v in key
                        ):
                            continue
                        if key in seen[idx]:
                            raise IntegrityError(
                                f"Duplicate {label}: "
                                f"{_format_key(cols, key)}"
                            )
                        seen[idx].add(key)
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
        with open(path, "a", newline="", encoding="utf-8") as f:
            write_csv_row(
                f,
                [name, TYPES["int"].to_csv(start), TYPES["bool"].to_csv(False)],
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
        # A primary key filled from a sequence is unique because of the
        # sequence, so it says nothing about whether the data repeats.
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
        structure = self.data_dir / f"{STRUCTURE}.csv"
        with open(structure, "a", newline="", encoding="utf-8") as f:
            write_csv_rows(
                f,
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
        keys = self.data_dir / f"{KEYS}.csv"
        with open(keys, "a", newline="", encoding="utf-8") as f:
            write_csv_rows(
                f,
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

    def table(self, table: str) -> Query:
        return Query(self, table)
