# Benchmarks

`python3 -m bench` times bidbms against SQLite, and PostgreSQL when it's
running, on the same rows and the same operations at 1,000, 10,000, 100,000 and
1,000,000 rows. Every answer is checked, so a fast wrong answer is reported as
wrong instead of winning.

## Running it

From the repository's root:

```sh
python3 -m bench                       # bidbms and SQLite, a few minutes
python3 -m bench --quick               # 1,000 and 10,000 rows: checks it all works
python3 -m bench --sizes 100000 --ops find_by_key,update_one
```

PostgreSQL needs a server and `psycopg`. A throwaway server in `/tmp`, reached
only through its Unix socket (`brew install postgresql@18` first):

```sh
PG=/opt/homebrew/opt/postgresql@18/bin
[ -f /tmp/bidbms-bench-pg/PG_VERSION ] || $PG/initdb -D /tmp/bidbms-bench-pg -U postgres --auth=trust
$PG/pg_ctl -D /tmp/bidbms-bench-pg -l /tmp/bidbms-bench-pg/server.log \
  -o "-k /tmp/bidbms-bench-pg -p 5434 -c listen_addresses=''" start
uv run --with 'psycopg[binary]' python -m bench --engines bidbms,sqlite,postgres
$PG/pg_ctl -D /tmp/bidbms-bench-pg stop
```

Without Homebrew, PostgreSQL in Docker works too, but every call then crosses
into Docker's virtual machine and back, which on a Mac made PostgreSQL's
`SELECT 1` take 188 µs instead of 10, and the report says so:

```sh
docker run -d --name bidbms-bench-postgres -p 127.0.0.1:5433:5432 \
  -e POSTGRES_HOST_AUTH_METHOD=trust postgres:18
uv run --with 'psycopg[binary]' python -m bench --engines bidbms,sqlite,postgres \
  --postgres-dsn "host=127.0.0.1 port=5433 user=postgres dbname=postgres"
docker rm -f bidbms-bench-postgres
```

It prints Markdown tables and saves every run as JSON in `bench/results/`
(ignored by git). It exits 1 when any answer was wrong.

For numbers to publish: plugged in, other apps and containers closed, and
PostgreSQL on the Mac itself. Run it three times and use only the numbers that
agree from run to run.

## What it measures

| Operation | What each engine does |
|---|---|
| Load every row | Its bulk path: bidbms `insert_many`, SQLite `executemany` in one transaction, PostgreSQL `COPY`. Three loads, each into a new, empty table |
| Read every row | `SELECT *`, every row back in Python |
| Find one row by its primary key | `title`, `author` and `copy` equal to one row's |
| Filter on a non-key column | `author` = Haruki Murakami (a quarter of the rows), and = Nobody (none) |
| Insert one row | A new key, so the uniqueness check has to look and find nothing |
| Refuse one row whose primary key is taken | The engine's duplicate-key error |
| Update one row / Delete one row | Found by its primary key |
| Round trip | `SELECT 1`: the least a call to the engine costs |

The table is the library app's `books` (`title`, `author`, `year`, `copy`,
`lent_at`, primary key `title, author, copy`), with row *i* being book *i* % 12
and `#i+1` on its title (`dataset.py`).

## How answers are checked

Every expected answer is worked out from the rows in Python, never by asking an
engine. A read's rows are compared by count and an order-free checksum. A
lookup must return exactly its row. A write must report one row changed, and
an insert or update is read back. Each write is then undone, outside the clock,
and the undo is checked too. Every engine's whole table is checked after
loading and again after all the writes. `tests/test_bench.py` gives the
benchmark engines that answer wrong, and expects each one caught.

## How it's kept fair

- **Same rows, same work.** Every engine loads identical rows, and run *k* of an
  operation works on the same row in every engine, a different row each run.
- **Only the engine's call is timed.** The key or row a call needs is made
  before the clock starts, and SQLite's and PostgreSQL's statements once per
  connection. Making a key takes about 0.4 µs, which inside the clock would add
  a tenth to SQLite's 4.6 µs lookup.
- **Matched durability.** bidbms never calls `fsync`, so by default SQLite
  (`synchronous=OFF`) and PostgreSQL (`synchronous_commit=off`) don't either.
  SQLite also uses its write-ahead log (`journal_mode=WAL`), as an app would:
  its default rollback journal makes and deletes a file on every write, which
  made each write at 1,000 rows take about 200 to 270 µs instead of 12 to 23. `--durability defaults`
  runs SQLite and PostgreSQL as they ship instead.
- **Each engine as an app would call it.** bidbms through its Query API, SQLite
  through `sqlite3` with statements cached, PostgreSQL through psycopg with
  prepared statements. Each write is its own transaction in all three.
- **Nothing left over from loading.** After each load, PostgreSQL's `VACUUM
  ANALYZE` and `CHECKPOINT`, then `os.sync()`, all outside the clock, so no
  engine's load is still being written to disk while another is timed.
  PostgreSQL's autovacuum is off for the table.
- **Warm, back-to-back runs.** One untimed warm-up, then each engine's runs back
  to back. Interleaving engines run by run made SQLite's lookup take 57 µs
  instead of about 10, and PostgreSQL's 650 µs instead of about 370: a 10 ms
  bidbms scan in between left the CPU's caches cold and PostgreSQL asleep.
- **Shared drift.** The engines' order rotates from one load or operation to the
  next, so a laptop warming up and slowing down isn't always on the same one.
- **Enough runs for a steady median.** Each engine runs an operation for about
  `--budget` seconds (1 s), at least `--min-runs` (5) and at most `--max-runs`
  (1,000) times. Each cell is the median.
- **Garbage collected once per operation**, never between runs: collecting
  before each run made SQLite's 4.7 µs lookup take 10 to 45 µs.
- **A busy machine is called out.** The load average is recorded as each
  operation starts, and a busy machine gets a warning at the top of the report.
  Every number whose runs spread wide is listed.

## What the numbers are

- **Warm.** Every engine's table is in the operating system's file cache, and
  each operation runs many times in a row: the best case, not what one call in
  the middle of an app's other work sees.
- **From Python.** SQLite's and PostgreSQL's numbers include the driver and
  making Python objects of the rows. They are SQLite and PostgreSQL as a Python
  app sees them, not their speed in C.
- **Each engine as it ships otherwise.** SQLite's table has a rowid, so a lookup
  by primary key walks the key's index, then the table. PostgreSQL keeps its
  default memory settings.
- **No fsync isn't equal safety.** Matched durability means no engine waits for
  the disk; what survives a crash still differs. With `--durability defaults`,
  macOS's `fsync` doesn't flush the drive's own cache (`F_FULLFSYNC` does, and
  SQLite's `fullfsync` is off), and PostgreSQL in Docker syncs inside its
  virtual machine.
- **bidbms stops at a duplicate.** Refusing a taken key reads the file up to that
  row, about half of it for the rows chosen here; inserting a new key reads all
  of it. SQLite and PostgreSQL look either up in their index.
- **PostgreSQL is a server.** Every call goes through its socket to another
  process and back, about 10 µs on a Mac for `SELECT 1`, which SQLite and bidbms,
  running inside the Python process, don't pay. The round trip row is that
  floor. In Docker it's far higher, and the report says when PostgreSQL ran
  there.

## Not measured yet

A cold start, several clients at once, and what survives a crash. And the
operations bidbms doesn't have yet: sorting, paging, counts, joins and
grouping.

## Adding to it

An engine is a class in `engines.py` with the same few methods (`open`, `load`,
`read_all`, `find`, `filter_eq`, `insert`, `update`, `delete`), added to
`ENGINES`; an SQL engine can start from `Sql`, which has all but `open`, `load`
and `insert`. An operation is an `Op` in `ops.py`: the arguments it makes before
the clock, the call it times, how its answer is checked, and how a write is
undone.
