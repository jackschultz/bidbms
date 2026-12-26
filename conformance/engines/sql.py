"""SQLite and PostgreSQL. The suite writes its own SQL for both, and leaves
nothing to a default that could differ between them."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, ClassVar

from ..shapes import (
    PYTHON_TYPES,
    SET_OPERATORS,
    Col,
    Count,
    Crashed,
    Delete,
    Filter,
    Group,
    Insert,
    InsertMany,
    Number,
    Outcome,
    Read,
    Refused,
    Rows,
    Table,
    Tables,
    Update,
    Value,
    type_of,
)
from . import Engine, Unavailable

STEPS = ("insert", "insert_many", "update", "delete", "read", "count")
QUERY = (
    "where",
    "where.in",
    "where.distinct",
    "where.any_of",
    "where.subquery",
    "where.col",
    "read.from_query",
    "order_by",
    "order_by.nulls",
)
SQL_FEATURES = frozenset(
    (
        *STEPS,
        *QUERY,
        "limit",
        "join",
        "join.left",
        "join.full",
        "group_by",
        "aggregate",
        "having",
        "null",
        "foreign_key",
    )
)
JOIN_WORDS = {"inner": "JOIN", "left": "LEFT JOIN", "full": "FULL OUTER JOIN"}


def q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _type_name(value: Value) -> str:
    """The type a bare Python value has, for SQL an engine printed itself."""
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, datetime):
        return "instant"
    for name, python_type in PYTHON_TYPES.items():
        if isinstance(value, python_type):
            return name
    raise TypeError(f"Not a value: {value!r}")


class SqlEngine(Engine):
    mark: ClassVar[str] = "?"
    type_names: ClassVar[dict[str, str]]
    table_suffix: ClassVar[str] = ""

    # What each system does its own way.

    def execute(self, sql: str, params: Sequence[Any] = ()) -> tuple[list, int]:
        """Run one statement: its rows, and how many rows it changed."""
        raise NotImplementedError

    def together(self) -> Any:
        """A block whose statements all happen, or none does."""
        raise NotImplementedError

    def reset(self) -> None:
        raise NotImplementedError

    def to_db(self, value: Value, type_name: str) -> Any:
        return value

    def from_db(self, value: Any, type_name: str) -> Value:
        return value

    def like(self, ref: str, op: str) -> str:
        raise NotImplementedError

    def contains(self, ref: str, op: str) -> str:
        raise NotImplementedError

    def paging(self, limit: int | None, offset: int | None) -> str:
        out = "" if limit is None else f" LIMIT {limit}"
        return out if offset is None else f"{out} OFFSET {offset}"

    # The SQL, the same for both.

    def start(self, tables: Sequence[Table]) -> None:
        self.reset()
        for table in tables:
            parts = [
                f"{q(c.name)} {self.type_names[c.type]}"
                + ("" if c.nullable else " NOT NULL")
                for c in table.columns
            ]
            parts.append(f"PRIMARY KEY ({', '.join(map(q, table.primary_key))})")
            parts += [f"UNIQUE ({', '.join(map(q, u))})" for u in table.unique]
            parts += [
                f"FOREIGN KEY ({q(column)}) REFERENCES {q(parent)} ({q(key)}) "
                "ON DELETE RESTRICT ON UPDATE RESTRICT"
                for column, parent, key in table.foreign_keys
            ]
            body = ", ".join(parts)
            self.execute(f"CREATE TABLE {q(table.name)} ({body}){self.table_suffix}")

    def load(self, table: Table, rows: Sequence[Sequence[Value]]) -> None:
        sql = self._insert_sql(table.name, table.names)
        with self.together():
            for row in rows:
                params = [
                    self.to_db(v, c.type)
                    for v, c in zip(row, table.columns, strict=True)
                ]
                self.execute(sql, params)

    def _insert_sql(self, table: str, columns: Sequence[str]) -> str:
        marks = ", ".join(self.mark for _ in columns)
        return f"INSERT INTO {q(table)} ({', '.join(map(q, columns))}) VALUES ({marks})"

    def _ref(self, table: str, column: str, joined: bool) -> str:
        if not joined:
            return q(column)
        if "." in column:
            table, column = column.split(".", 1)
        return f"{q(table)}.{q(column)}"

    def _conditions(
        self,
        tables: Tables,
        keyword: str,
        filters: Sequence[Filter],
        ref_of: Callable[[str], str],
        kind_of: Callable[[str], str],
    ) -> tuple[str, list[Any]]:
        """A WHERE or HAVING clause and its parameters, or "" for no filters."""
        params: list[Any] = []

        def write(item: Filter) -> str:
            if isinstance(item, Group):
                word = " OR " if item.kind == "any_of" else " AND "
                return "(" + word.join(write(each) for each in item.filters) + ")"
            column, op, value = item
            ref = ref_of(column)
            kind = kind_of(column)
            if isinstance(value, Read):
                inner, inner_params = self._read_sql(value, tables)
                params.extend(inner_params)
                return f"{ref} {op.upper()} ({inner})"
            if isinstance(value, Col):
                return f"{ref} {op.upper()} {ref_of(value.name)}"
            if op in SET_OPERATORS:
                if not value:
                    return "1 = 0" if op == "in" else "1 = 1"
                params.extend(self.to_db(v, kind) for v in value)
                return f"{ref} {op.upper()} ({', '.join(self.mark for _ in value)})"
            if op in ("is", "is not"):
                return f"{ref} {op.upper()} NULL"
            if op in ("like", "ilike"):
                params.append(value)
                return self.like(ref, op)
            if op in ("contains", "icontains"):
                params.append(value)
                return self.contains(ref, op)
            params.append(self.to_db(value, kind))
            return f"{ref} {op.upper()} {self.mark}"

        if not filters:
            return "", params
        return f" {keyword} " + " AND ".join(write(item) for item in filters), params

    def _where(
        self,
        tables: Tables,
        table: str,
        filters: Sequence[Filter],
        joined: bool = False,
    ) -> tuple[str, list[Any]]:
        return self._conditions(
            tables,
            "WHERE",
            filters,
            lambda column: self._ref(table, column, joined),
            lambda column: type_of(tables, table, column),
        )

    def _written_where(
        self, tables: Tables, step: Update | Delete
    ) -> tuple[str, list[Any]]:
        """The WHERE that picks the rows a write changes."""
        return self._where(tables, step.table, step.where)

    def _values(self, tables: Tables, table: str, values: dict) -> list[Any]:
        return [self.to_db(v, type_of(tables, table, c)) for c, v in values.items()]

    def do_insert(self, step: Insert, tables: Tables) -> Outcome:
        sql = self._insert_sql(step.table, list(step.values))
        self.execute(sql, self._values(tables, step.table, dict(step.values)))
        return Number(1)

    def do_insert_many(self, step: InsertMany, tables: Tables) -> Outcome:
        with self.together():
            for row in step.rows:
                sql = self._insert_sql(step.table, list(row))
                self.execute(sql, self._values(tables, step.table, dict(row)))
        return Number(len(step.rows))

    def do_update(self, step: Update, tables: Tables) -> Outcome:
        sets = ", ".join(f"{q(c)} = {self.mark}" for c in step.values)
        where, params = self._written_where(tables, step)
        values = self._values(tables, step.table, dict(step.values))
        sql = f"UPDATE {q(step.table)} SET {sets}{where}"
        return Number(self.execute(sql, [*values, *params])[1])

    def do_delete(self, step: Delete, tables: Tables) -> Outcome:
        where, params = self._written_where(tables, step)
        return Number(self.execute(f"DELETE FROM {q(step.table)}{where}", params)[1])

    def do_count(self, step: Count, tables: Tables) -> Outcome:
        where, params = self._where(tables, step.table, step.where)
        rows, _ = self.execute(f"SELECT COUNT(*) FROM {q(step.table)}{where}", params)
        return Number(rows[0][0])

    def _agg_sql(self, table: str, func: str, column: str, joined: bool) -> str:
        if func == "count":
            target = "*" if column == "*" else self._ref(table, column, joined)
            return f"COUNT({target})"
        ref = self._ref(table, column, joined)
        if func == "count_distinct":
            return f"COUNT(DISTINCT {ref})"
        return f"{func.upper()}({ref})"

    def do_read(self, step: Read, tables: Tables) -> Outcome:
        rows, _ = self.execute(*self._read_sql(step, tables))
        return self._rows(step.columns(tables), step.column_types(tables), rows)

    def _read_sql(
        self, step: Read, tables: Tables, *, as_table: bool = False
    ) -> tuple[str, list[Any]]:
        """A SELECT and its parameters. As a table, its columns drop their own
        table's name, so that the read around it can add this one's."""
        params: list[Any] = []
        named = dict(step.named)

        def source(name: str) -> str:
            if name not in named:
                return q(name)
            inner, inner_params = self._read_sql(named[name], outside, as_table=True)
            params.extend(inner_params)
            return f"({inner}) AS {q(name)}"

        def alias(column: str) -> str:
            return q(column.rpartition(".")[2] if as_table else column)

        outside, tables = tables, step.scope(tables)
        joined = bool(step.joins)
        columns = step.columns(tables)
        agg_exprs = {
            a.alias: self._agg_sql(step.table, a.func, a.column, joined)
            for a in step.aggregates
        }
        select: list[str] = []
        for c in columns:
            if c in agg_exprs:
                select.append(f"{agg_exprs[c]} AS {q(c)}")
            elif joined:
                select.append(f"{self._ref(step.table, c, True)} AS {alias(c)}")
            else:
                select.append(q(c))
        sql = f"SELECT {', '.join(select)} FROM {source(step.table)}"
        for join in step.joins:
            left, right = (self._ref(step.table, c, True) for c in join.on)
            word = JOIN_WORDS[join.kind]
            sql += f" {word} {source(join.table)} ON {left} = {right}"
        where, where_params = self._where(tables, step.table, step.where, joined)
        sql += where
        params += where_params
        if step.group_by:
            group_refs = ", ".join(
                self._ref(step.table, c, joined) for c in step.group_by
            )
            sql += f" GROUP BY {group_refs}"
        if step.having:
            having, having_params = self._conditions(
                tables,
                "HAVING",
                step.having,
                lambda c: agg_exprs.get(c) or self._ref(step.table, c, joined),
                step.post_types(tables).__getitem__,
            )
            sql += having
            params += having_params
        if step.order_by:
            order_parts: list[str] = []
            for c, way, nulls in step.order_by:
                ref = q(c) if c in agg_exprs else self._ref(step.table, c, joined)
                order_parts.append(f"{ref} {way.upper()} NULLS {nulls.upper()}")
            sql += " ORDER BY " + ", ".join(order_parts)
        return sql + self.paging(step.limit, step.offset), params

    def _rows(self, columns: tuple, types: tuple, rows: list) -> Rows:
        answer = tuple(
            tuple(self.from_db(v, t) for v, t in zip(row, types, strict=True))
            for row in rows
        )
        return Rows(tuple(columns), tuple(types), answer)

    def run_printed(
        self, sql: str, params: Sequence[Value], columns: tuple, types: tuple
    ) -> Outcome:
        """Run SQL another engine printed, with ? for each value."""
        if self.mark != "?":
            sql = sql.replace("%", "%%").replace("?", self.mark)
        given = [
            self.to_db(v, _type_name(v)) if v is not None else None for v in params
        ]
        try:
            rows, _ = self.execute(sql, given)
        except Exception as exc:
            why = self.refusal(exc)
            return Refused(why) if why else Crashed(f"{type(exc).__name__}: {exc}")
        if not columns:
            return Number(rows[0][0])
        return self._rows(columns, types, rows)


class Sqlite(SqlEngine):
    """SQLite, in memory, with STRICT tables so a column keeps its type.

    It has no decimal type and its LIKE ignores case, so it leaves those out.
    """

    name = "sqlite"
    table_suffix = " STRICT"
    type_names: ClassVar[dict[str, str]] = {
        "int": "INTEGER",
        "text": "TEXT",
        "bool": "INTEGER",
        "float": "REAL",
        "date": "TEXT",
        "instant": "TEXT",
    }

    def __init__(self) -> None:
        self.db = self._connect()

    def _written_where(
        self, tables: Tables, step: Update | Delete
    ) -> tuple[str, list[Any]]:
        """Every row is picked before any changes. SQLite 3.40 can run a subquery
        partway through a delete, when some of the rows it reads are gone."""
        where, params = self._where(tables, step.table, step.where)
        rows = f"SELECT rowid FROM {q(step.table)}{where}"
        return f" WHERE rowid IN ({rows})", params

    @staticmethod
    def _connect() -> sqlite3.Connection:
        db = sqlite3.connect(":memory:", isolation_level=None)
        # SQLite checks foreign keys only on a connection that asks for it
        db.execute("PRAGMA foreign_keys = ON")
        return db

    def version(self) -> str:
        return sqlite3.sqlite_version

    def features(self) -> frozenset[str]:
        return SQL_FEATURES | {f"type.{name}" for name in self.type_names}

    def reset(self) -> None:
        self.db.close()
        self.db = self._connect()

    def close(self) -> None:
        self.db.close()

    def execute(self, sql: str, params: Sequence[Any] = ()) -> tuple[list, int]:
        found = self.db.execute(sql, tuple(params))
        return found.fetchall(), found.rowcount

    @contextmanager
    def together(self) -> Iterator[None]:
        self.db.execute("BEGIN")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    def paging(self, limit: int | None, offset: int | None) -> str:
        # SQLite takes an OFFSET only after a LIMIT, and -1 means no limit
        return super().paging(
            -1 if limit is None and offset is not None else limit, offset
        )

    def to_db(self, value: Value, type_name: str) -> Any:
        if value is None:
            return None
        if type_name == "bool":
            return int(value)
        if type_name == "date":
            return value.isoformat()
        if type_name == "instant":
            # one fixed width, so the text sorts the way the instants do
            utc = value.astimezone(UTC).isoformat(timespec="microseconds")
            return utc.replace("+00:00", "Z")
        return value

    def from_db(self, value: Any, type_name: str) -> Value:
        if value is None:
            return None
        if type_name == "bool":
            return bool(value)
        if type_name == "date":
            return date.fromisoformat(value)
        if type_name == "instant":
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        return value

    def refusal(self, exc: Exception) -> str | None:
        if not isinstance(exc, sqlite3.IntegrityError):
            return None
        text = str(exc)
        if "UNIQUE constraint failed" in text:
            return "duplicate_key"
        if "NOT NULL constraint failed" in text:
            return "null_not_allowed"
        if "FOREIGN KEY constraint failed" in text:
            return "foreign_key"
        return "wrong_type" if "cannot store" in text else "integrity"


# The throwaway server bench/README.md starts, reached through its socket.
DEFAULT_DSN = "host=/tmp/bidbms-bench-pg port=5434 user=postgres dbname=postgres"
SQLSTATES = {
    "23505": "duplicate_key",
    "23502": "null_not_allowed",
    "23503": "foreign_key",
    "23001": "foreign_key",  # what RESTRICT raises from PostgreSQL 18
    "22P02": "wrong_type",
    "42804": "wrong_type",
}


class Postgres(SqlEngine):
    """PostgreSQL through psycopg, in a schema of its own that each case empties.

    The pg_c_utf8 collation, new in version 17, sorts text as Python does."""

    name = "postgresql"
    mark = "%s"
    type_names: ClassVar[dict[str, str]] = {
        "int": "bigint",
        "text": "text COLLATE pg_c_utf8",
        "bool": "boolean",
        "float": "double precision",
        "decimal": "numeric",
        "date": "date",
        "instant": "timestamptz",
    }

    def __init__(self, dsn: str | None = None) -> None:
        try:
            import psycopg
        except ImportError as exc:
            raise Unavailable("psycopg is not installed") from exc
        self.psycopg = psycopg
        dsn = dsn or os.environ.get("BIDBMS_POSTGRES_DSN") or DEFAULT_DSN
        try:
            # The next case reuses table names, which breaks a prepared statement.
            self.db = psycopg.connect(dsn, autocommit=True, prepare_threshold=None)
        except psycopg.OperationalError as exc:
            # the reason can hold the address, which may be private: leave it out
            raise Unavailable("no PostgreSQL server answered") from exc
        if self.db.info.server_version < 170000:
            self.db.close()
            raise Unavailable("PostgreSQL is older than version 17")
        self.db.execute("SET TIME ZONE 'UTC'")

    def version(self) -> str:
        return self.db.execute("SHOW server_version").fetchone()[0].split()[0]

    def features(self) -> frozenset[str]:
        types = {f"type.{name}" for name in self.type_names}
        return SQL_FEATURES | types | {"where.like", "where.contains"}

    def reset(self) -> None:
        self.db.execute("DROP SCHEMA IF EXISTS conformance CASCADE")
        self.db.execute("CREATE SCHEMA conformance")
        self.db.execute("SET search_path TO conformance")

    def close(self) -> None:
        self.db.close()

    def execute(self, sql: str, params: Sequence[Any] = ()) -> tuple[list, int]:
        found = self.db.execute(sql, tuple(params))
        return (found.fetchall() if found.description else []), found.rowcount

    def together(self) -> Any:
        return self.db.transaction()

    def like(self, ref: str, op: str) -> str:
        return f"{ref} {op.upper()} {self.mark} ESCAPE ''"

    def contains(self, ref: str, op: str) -> str:
        if op == "icontains":
            return f"strpos(lower({ref}), lower({self.mark}::text)) > 0"
        return f"strpos({ref}, {self.mark}::text) > 0"

    def to_db(self, value: Value, type_name: str) -> Any:
        if type_name == "decimal" and value is not None:
            return Decimal(value)
        return value

    def refusal(self, exc: Exception) -> str | None:
        if isinstance(exc, self.psycopg.DataError) and exc.sqlstate is None:
            return "bad_value"  # psycopg refused the value before sending it
        state = getattr(exc, "sqlstate", None)
        if state is None:
            return None
        if state in SQLSTATES:
            return SQLSTATES[state]
        return "bad_value" if state.startswith("22") else None
