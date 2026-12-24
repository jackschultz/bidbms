"""SQLite and PostgreSQL: the suite writes its own SQL for both.

The SQL says everything out loud and leaves nothing to a system's defaults:
every column is named, text sorts by character code, NULLs are placed, and
LIKE has no escape character. A foreign key says what a delete or an update
of the row it points at does: both are refused. A default that differs
between two systems would otherwise show up as a difference between engines.
"""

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
    Count,
    Crashed,
    Delete,
    Filter,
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
QUERY = ("where", "where.in", "where.distinct", "order_by", "order_by.nulls")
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
                params = [self.to_db(v, c.type) for v, c in zip(row, table.columns)]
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
        keyword: str,
        filters: Sequence[Filter],
        ref_of: Callable[[str], str],
        kind_of: Callable[[str], str],
    ) -> tuple[str, list[Any]]:
        """A WHERE or HAVING clause and its parameters, or "" for no filters."""
        clauses: list[str] = []
        params: list[Any] = []
        for column, op, value in filters:
            ref = ref_of(column)
            kind = kind_of(column)
            if op in SET_OPERATORS:
                if not value:
                    clauses.append("1 = 0" if op == "in" else "1 = 1")
                    continue
                marks = ", ".join(self.mark for _ in value)
                clauses.append(f"{ref} {op.upper()} ({marks})")
                params += [self.to_db(v, kind) for v in value]
            elif op in ("is", "is not"):
                clauses.append(f"{ref} {op.upper()} NULL")
            elif op in ("like", "ilike"):
                clauses.append(self.like(ref, op))
                params.append(value)
            else:
                clauses.append(f"{ref} {op.upper()} {self.mark}")
                params.append(self.to_db(value, kind))
        if not clauses:
            return "", params
        return f" {keyword} " + " AND ".join(clauses), params

    def _where(
        self,
        tables: Tables,
        table: str,
        filters: Sequence[Filter],
        joined: bool = False,
    ) -> tuple[str, list[Any]]:
        return self._conditions(
            "WHERE",
            filters,
            lambda column: self._ref(table, column, joined),
            lambda column: type_of(tables, table, column),
        )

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
        where, params = self._where(tables, step.table, step.where)
        values = self._values(tables, step.table, dict(step.values))
        sql = f"UPDATE {q(step.table)} SET {sets}{where}"
        return Number(self.execute(sql, [*values, *params])[1])

    def do_delete(self, step: Delete, tables: Tables) -> Outcome:
        where, params = self._where(tables, step.table, step.where)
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
        joined = bool(step.joins)
        columns = step.columns(tables)
        types = step.column_types(tables)
        agg_exprs = {
            a.alias: self._agg_sql(step.table, a.func, a.column, joined)
            for a in step.aggregates
        }
        select: list[str] = []
        for c in columns:
            if c in agg_exprs:
                select.append(f"{agg_exprs[c]} AS {q(c)}")
            elif joined:
                select.append(f"{self._ref(step.table, c, True)} AS {q(c)}")
            else:
                select.append(q(c))
        sql = f"SELECT {', '.join(select)} FROM {q(step.table)}"
        for join in step.joins:
            left, right = (self._ref(step.table, c, True) for c in join.on)
            sql += f" {JOIN_WORDS[join.kind]} {q(join.table)} ON {left} = {right}"
        where, params = self._where(tables, step.table, step.where, joined)
        sql += where
        if step.group_by:
            group_refs = ", ".join(
                self._ref(step.table, c, joined) for c in step.group_by
            )
            sql += f" GROUP BY {group_refs}"
        if step.having:
            having, having_params = self._conditions(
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
                ref = (
                    q(c)
                    if c in agg_exprs
                    else self._ref(step.table, c, joined)
                )
                order_parts.append(f"{ref} {way.upper()} NULLS {nulls.upper()}")
            sql += " ORDER BY " + ", ".join(order_parts)
        sql += self.paging(step.limit, step.offset)
        rows, _ = self.execute(sql, params)
        return self._rows(columns, types, rows)

    def _rows(self, columns: tuple, types: tuple, rows: list) -> Rows:
        answer = tuple(
            tuple(self.from_db(v, t) for v, t in zip(row, types)) for row in rows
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
    type_names = {
        "int": "INTEGER",
        "text": "TEXT",
        "bool": "INTEGER",
        "float": "REAL",
        "date": "TEXT",
        "instant": "TEXT",
    }

    def __init__(self) -> None:
        self.db = self._connect()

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

    Text columns take the pg_c_utf8 collation, which sorts by character code
    as Python does and follows Unicode for upper and lower case. PostgreSQL
    has it from version 17. The session's time zone is UTC.
    """

    name = "postgresql"
    mark = "%s"
    type_names = {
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
            # no prepared statements: cases reuse table names with other columns,
            # and a statement prepared for one would be wrong for the next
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
        return SQL_FEATURES | types | {"where.like"}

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
