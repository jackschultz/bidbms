"""The engines the benchmark measures, each behind the same few calls.

Every call is what an app would write: bidbms through its Query API, SQLite
through Python's sqlite3, PostgreSQL through psycopg. Answers come back in each
engine's own shape (bidbms's dicts, the others' tuples) and are turned into
tuples for checking only after the clock has stopped.

Durability is matched by default: no engine calls fsync on a write, because
bidbms never does. With --durability defaults, SQLite and PostgreSQL run as they
ship and call fsync on every commit.

Everything an operation needs is made before the clock starts: SQLite's and
PostgreSQL's statements once per connection, and the row or key by the caller.
"""

import platform
import sqlite3
from pathlib import Path

from bidbms import BIDBMS, IntegrityError

from .dataset import COLUMNS, PRIMARY_KEY, TABLE, Row, as_tuple

Key = tuple[str | int, ...]


class Duplicate(Exception):
    """The engine refused a row because its primary key is already in the table."""


class Unavailable(Exception):
    """The engine can't be measured on this machine, and what to do about it."""


class Engine:
    name = ""  # what --engines calls it
    label = ""  # what the tables call it

    def open(self, folder: Path, durability: str) -> None:
        """Make an empty books table; nothing here is timed."""
        raise NotImplementedError

    def settings(self) -> dict[str, str]:
        """What a reader needs to judge the numbers: version, durability, setup."""
        raise NotImplementedError

    def prepare(self, rows: list[Row]) -> object:
        """Rows in the shape this engine's bulk load takes, made before timing."""
        return rows

    def load(self, prepared: object) -> None:
        raise NotImplementedError

    def settle(self) -> None:
        """Untimed housekeeping after the load, such as PostgreSQL's VACUUM."""

    def read_all(self) -> object:
        raise NotImplementedError

    def find(self, key: Key) -> object:
        raise NotImplementedError

    def filter_eq(self, column: str, value: str | int) -> object:
        raise NotImplementedError

    def insert(self, values: Row) -> None:
        """Insert one row; raise Duplicate when its primary key is taken."""
        raise NotImplementedError

    def update(self, key: Key, column: str, value: str | int) -> int:
        raise NotImplementedError

    def delete(self, key: Key) -> int:
        raise NotImplementedError

    def tuples(self, found: object) -> list[tuple[str | int, ...]]:
        """An answer as tuples in COLUMNS order, for checking."""
        return [tuple(values) for values in found]

    def round_trip(self) -> None:
        """The cheapest call the engine answers (SELECT 1), when it has one."""
        raise NotImplementedError

    def close(self) -> None:
        pass


class Bidbms(Engine):
    name = "bidbms"
    label = "bidbms"

    def open(self, folder: Path, durability: str) -> None:
        self.db = BIDBMS(folder / "bidbms")
        names = {str: "text", int: "int"}
        columns = {col: names[kind] for col, kind in COLUMNS.items()}
        self.db.create_table(TABLE, columns, primary_key=PRIMARY_KEY)
        self.books = self.db.table(TABLE)

    def settings(self) -> dict[str, str]:
        return {
            "client": "its Query API, in this process",
            "storage": "one CSV file per table, read top to bottom on every call",
            "durability": "never calls fsync, in either mode",
        }

    def load(self, prepared: object) -> None:
        self.books.insert_many(prepared)

    def _by_key(self, key: Key):
        query = self.books
        for col, val in zip(PRIMARY_KEY, key, strict=True):
            query = query.where(col, "=", val)
        return query

    def read_all(self) -> object:
        return self.books.select("*").all()

    def find(self, key: Key) -> object:
        return self._by_key(key).select("*").all()

    def filter_eq(self, column: str, value: str | int) -> object:
        return self.books.where(column, "=", value).select("*").all()

    def insert(self, values: Row) -> None:
        try:
            self.books.insert(**values)
        except IntegrityError as exc:
            raise Duplicate(str(exc)) from exc

    def update(self, key: Key, column: str, value: str | int) -> int:
        return self._by_key(key).update(**{column: value})

    def delete(self, key: Key) -> int:
        return self._by_key(key).delete()

    def tuples(self, found: object) -> list[tuple[str | int, ...]]:
        return [as_tuple(values) for values in found]


class Sql(Engine):
    """What SQLite and PostgreSQL share: the same statements but for the marks."""

    mark = "?"  # a positional parameter
    named = ":{}"  # a named one

    def _statements(self) -> None:
        where = " AND ".join(f"{col} = {self.mark}" for col in PRIMARY_KEY)
        names = ", ".join(COLUMNS)
        self.sql_all = f"SELECT * FROM {TABLE}"
        self.sql_find = f"SELECT * FROM {TABLE} WHERE {where}"
        self.sql_filter = {
            col: f"SELECT * FROM {TABLE} WHERE {col} = {self.mark}" for col in COLUMNS
        }
        self.sql_update = {
            col: f"UPDATE {TABLE} SET {col} = {self.mark} WHERE {where}"
            for col in COLUMNS
        }
        self.sql_delete = f"DELETE FROM {TABLE} WHERE {where}"
        named = ", ".join(self.named.format(col) for col in COLUMNS)
        self.sql_insert = f"INSERT INTO {TABLE} ({names}) VALUES ({named})"
        marks = ", ".join([self.mark] * len(COLUMNS))
        self.sql_load = f"INSERT INTO {TABLE} ({names}) VALUES ({marks})"

    def prepare(self, rows: list[Row]) -> object:
        return [as_tuple(values) for values in rows]

    def read_all(self) -> object:
        return self.conn.execute(self.sql_all).fetchall()

    def find(self, key: Key) -> object:
        return self.conn.execute(self.sql_find, key).fetchall()

    def filter_eq(self, column: str, value: str | int) -> object:
        return self.conn.execute(self.sql_filter[column], (value,)).fetchall()

    def update(self, key: Key, column: str, value: str | int) -> int:
        return self.conn.execute(self.sql_update[column], (value, *key)).rowcount

    def delete(self, key: Key) -> int:
        return self.conn.execute(self.sql_delete, key).rowcount

    def round_trip(self) -> None:
        self.conn.execute("SELECT 1").fetchone()

    def close(self) -> None:
        self.conn.close()


SQLITE_SYNC = {
    0: "synchronous=OFF (never calls fsync)",
    1: "synchronous=NORMAL (fsync at checkpoints)",
    2: "synchronous=FULL (fsync on every commit)",
}


class Sqlite(Sql):
    name = "sqlite"
    label = "SQLite"

    def open(self, folder: Path, durability: str) -> None:
        folder.mkdir(parents=True, exist_ok=True)
        # Autocommit: every statement is its own transaction, as every bidbms
        # call is its own write
        self.conn = sqlite3.connect(folder / "bench.db", isolation_level=None)
        if durability == "matched":
            # No fsync, and the write-ahead log an app would turn on, so a
            # commit appends to one file instead of making and deleting a
            # rollback journal
            self.conn.execute("PRAGMA journal_mode = WAL")
            self.conn.execute("PRAGMA synchronous = OFF")
        types = {str: "TEXT", int: "INTEGER"}
        cols = ", ".join(f"{c} {types[t]} NOT NULL" for c, t in COLUMNS.items())
        self.conn.execute(
            f"CREATE TABLE {TABLE} ({cols}, "
            f"PRIMARY KEY ({', '.join(PRIMARY_KEY)})) STRICT"
        )
        self._statements()

    def settings(self) -> dict[str, str]:
        sync = self.conn.execute("PRAGMA synchronous").fetchone()[0]
        journal = self.conn.execute("PRAGMA journal_mode").fetchone()[0]
        return {
            "version": sqlite3.sqlite_version,
            "client": "Python's sqlite3, in this process",
            "storage": "one file; a B-tree table plus the primary key's B-tree index",
            "durability": f"{SQLITE_SYNC.get(sync, f'synchronous={sync}')}, "
            f"journal_mode={journal}",
            "transactions": "autocommit: each statement commits on its own",
        }

    def load(self, prepared: object) -> None:
        self.conn.execute("BEGIN")
        self.conn.executemany(self.sql_load, prepared)
        self.conn.execute("COMMIT")

    def insert(self, values: Row) -> None:
        try:
            self.conn.execute(self.sql_insert, values)
        except sqlite3.IntegrityError as exc:
            raise Duplicate(str(exc)) from exc


# The throwaway server bench/README.md starts, through its Unix socket
POSTGRES_DSN = "host=/tmp/bidbms-bench-pg port=5434 user=postgres dbname=postgres"


class Postgres(Sql):
    name = "postgres"
    label = "PostgreSQL"
    mark = "%s"
    named = "%({})s"

    def __init__(self, dsn: str = POSTGRES_DSN) -> None:
        self.dsn = dsn

    def open(self, folder: Path, durability: str) -> None:
        try:
            import psycopg
        except ImportError as exc:
            raise Unavailable(
                "psycopg isn't installed: pip install 'psycopg[binary]'"
            ) from exc
        self.psycopg = psycopg
        try:
            # prepare_threshold=0: every statement is prepared on the server from
            # its first run, as sqlite3 caches every statement it parses, so no
            # run is timed half before and half after psycopg starts preparing
            self.conn = psycopg.connect(self.dsn, autocommit=True, prepare_threshold=0)
        except psycopg.OperationalError as exc:
            raise Unavailable(
                "PostgreSQL isn't answering; start it as bench/README.md says"
            ) from exc
        if durability == "matched":
            self.conn.execute("SET synchronous_commit = off")
        types = {str: "text", int: "bigint"}
        cols = ", ".join(f"{c} {types[t]} NOT NULL" for c, t in COLUMNS.items())
        self.conn.execute(f"DROP TABLE IF EXISTS {TABLE}")
        # No autovacuum, so it never runs in the middle of a timed run
        self.conn.execute(
            f"CREATE TABLE {TABLE} ({cols}, PRIMARY KEY ({', '.join(PRIMARY_KEY)})) "
            "WITH (autovacuum_enabled = false)"
        )
        self._statements()

    def settings(self) -> dict[str, str]:
        def show(name: str) -> str:
            return str(self.conn.execute(f"SHOW {name}").fetchone()[0])

        info = self.conn.info
        reached = (
            f"a Unix socket in {info.host}"
            if info.host.startswith("/")
            else f"TCP to {info.host}:{info.port}"
        )
        sync = show("synchronous_commit")
        built_for = self.conn.execute("SELECT version()").fetchone()[0]
        out = {
            "version": show("server_version"),
            "client": f"psycopg {self.psycopg.__version__} "
            f"({self.psycopg.pq.__impl__}), prepared statements, {reached}",
            "server": built_for,
            "storage": "a heap table plus the primary key's B-tree index",
            "durability": f"synchronous_commit={sync} "
            + ("(never calls fsync)" if sync == "off" else "(fsync on every commit)"),
            "transactions": "autocommit: each statement commits on its own",
        }
        if platform.system() == "Darwin" and "linux" in built_for.lower():
            out["note"] = (
                "PostgreSQL ran in a Linux virtual machine (Docker), so every call "
                "crossed into the VM and back: its round trip row is that floor. "
                "For numbers to publish, run PostgreSQL on the Mac itself."
            )
        return out

    def load(self, prepared: object) -> None:
        names = ", ".join(COLUMNS)
        with (
            self.conn.cursor() as cur,
            cur.copy(f"COPY {TABLE} ({names}) FROM STDIN") as copy,
        ):
            for values in prepared:
                copy.write_row(values)

    def settle(self) -> None:
        # Visibility map and planner statistics, then every dirty page to disk,
        # so neither lands in the middle of a timed run
        self.conn.execute(f"VACUUM ANALYZE {TABLE}")
        self.conn.execute("CHECKPOINT")

    def insert(self, values: Row) -> None:
        try:
            self.conn.execute(self.sql_insert, values)
        except self.psycopg.errors.UniqueViolation as exc:
            raise Duplicate(str(exc)) from exc

    def close(self) -> None:
        self.conn.execute(f"DROP TABLE IF EXISTS {TABLE}")
        self.conn.close()


ENGINES: dict[str, type[Engine]] = {e.name: e for e in (Bidbms, Sqlite, Postgres)}
