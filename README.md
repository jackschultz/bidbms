# bidbms

`bidbms` (Bigish Database Management System) is a database management system built step by step in Python for the databases series on [bigishdata.com](https://bigishdata.com). It is written for learning how databases work, not for storing real data.

Requires Python 3.13 or newer, using only the standard library.

## Posts

`main` tracks the newest post in the series. Check out a post's tag (`git checkout <tag>`) to see the code as that post left it.

| Post | Tag | What it adds |
|---|---|---|
| [What is a database?](https://bigishdata.com/2026/11/what-is-a-database/) | `what-is-a-database` | CSV tables, `_structure.csv`, typed inserts, and sequential-scan reads |
| [Updates and deletes](https://bigishdata.com/2026/12/updates-and-deletes/) | `updates-and-deletes` | `update`, `delete`, `update_all`, `delete_all`, `insert_many`, temp-file rewrite with `os.replace`, and 1M-row benchmark |
| [Building a Query Builder in Python (Query Objects, Lazy Validation & .sql())](https://www.youtube.com/watch?v=BNIsLAXtxZM) | `query-builders` | Immutable `Query` from `db.table(name)` for every read and write, required `select()`, validation deferred to terminal calls, and `Query.sql()` |
| [Uniqueness and Primary Keys: How Databases Tell Rows Apart](https://www.youtube.com/watch?v=rNRBXfsFEKg) | `what-is-a-primary-key` | Required `primary_key`, `unique` rules, `_keys.csv`, `IntegrityError` on every insert and update, updatable key columns, and the 1M-row uniqueness-scan benchmark |
| [How Auto-Increment IDs Work (and Building Database Sequences From Scratch)](https://www.youtube.com/watch?v=DORlyRXJVN4) | `boring-ids-and-sequences` | Standalone `Sequence` class (`next`, `current`, `set`), `_sequences.csv` (`name,last_value,is_called`), column `defaults` in `_structure.csv`, sequenced-PK uniqueness safeguard, zero burned IDs on failed writes, and single-scan taken-ID skipping |
| [How a Database Executes a Query](https://www.youtube.com/watch?v=BB13SBSUTt4) | `query-execution-pipeline` | Iterator-model execution engine in `bidbms/executor.py` (`PlanNode`, `Scan`, `Filter`, `Sort`, `Offset`, `Limit`, `Project`, `Count`, `Analyze`, 10-operator `OPERATORS`), `.order_by()`, `.limit()`, `.offset()`, `.first()`, `.count()`, `.explain(analyze=True)`, and 1M-row execution benchmarks |
| [Building a Strict Database Type System in Python](https://www.youtube.com/watch?v=WHWrpGGfU1Q) | `data-types` | Strict scalar type registry in `bidbms/types.py` (`ColumnType`, `TYPES`) with seven types (`int`, `text`, `bool`, `float`, `decimal`, `date`, `instant`), CSV boundary validation/parsing/sorting, `_sequences.is_called` upgraded to `bool`, and `books` schema migration (`hardcover`, `rating`, `acquired_on`, `added_at`) |
| [Adding NULL to Our Python Database](https://www.youtube.com/watch?v=nm5THnsSIcE) | `null-values` | `Column(type, nullable=..., default=...)` specs (`NOT NULL` by default), PostgreSQL-style CSV quoting (`csv.QUOTE_NOTNULL`, empty cell = `NULL`, `""` = empty string), three-valued filter comparisons (`is`, `is not`, `is distinct from`, `is not distinct from`), `NULLS LAST` sorting in both directions, nullable `UNIQUE` keys with non-nullable `PRIMARY KEY`, and `Query.copy_from_csv()` |
| [Adding Foreign Keys to Our Python Database](https://www.youtube.com/watch?v=jgXEuW6DgpI) | `foreign-keys` | `foreign_keys=` in `create_table`, `ref_table`/`ref_column` columns in `_keys.csv`, referencing-side checks (`insert`, `insert_many`, `update`, `update_all`), referenced-side `RESTRICT` checks (`delete`, `delete_all`, key `update`), and three-table `library-app` (`books`, `friends`, `loans`) |
| [Building SQL Joins From Scratch in Python](https://www.youtube.com/watch?v=7TuQA2O3kS4) | `joins` | `.join()`, `.left_join()` and `.full_join()` with `on=`, a `NestedLoopJoin` node that reads the second table again for each row of the first (`loops` in `explain(analyze=True)`), `table.column` names in a joined query and its rows, and lists of loans with their books and friends in `library-app` |

## Quick start

```sh
git clone https://github.com/jackschultz/bidbms.git
cd bidbms/library-app
PYTHONPATH=.. python3 create.py
PYTHONPATH=.. python3 query.py
PYTHONPATH=.. python3 update.py
PYTHONPATH=.. python3 query.py
```

`create.py` creates `data/_structure.csv`, `data/_keys.csv`, `data/_sequences.csv`, `data/books.csv`, `data/friends.csv`, and `data/loans.csv` beside `library-app/`. It creates three sequences (`item_numbers`, `friend_numbers`, `loan_numbers`) and three tables (`books`, `friends`, and `loans`, with `foreign_keys={"book_id": ("books", "id"), "friend_id": ("friends", "id")}` on `loans`), then bulk-loads rows from `books.csv`, `friends.csv`, and `loans.csv` via `copy_from_csv(...)` without giving them ids. `data/` is gitignored and does not have to live inside the repository — pass any folder path to `BIDBMS(...)`. `query.py` joins `loans`, `books`, and `friends` to list open loans (`returned_at IS NULL`) with due dates, runs a `LEFT JOIN` across all friends (including Mike with zero loans) and an anti-join (`loans.id IS NULL`), and prints the 3-table join's branching `explain(analyze=True)` plan.

`update.py` marks loan `#4` (*Kafka on the Shore*) returned and updates its rating to `4.75`, lends *Lonesome Dove* (`book_id=1`) to Mike (`friend_id=3`), deletes *The Unconsoled* (`id=12`, which has no loans), and demonstrates two foreign key refusals: inserting a loan for a missing `book_id=99` and deleting Sara (`id=1`) while loans still reference her. `item_numbers` stays at `last_value=12, is_called=true`: `current()` returns 12 and the next book left without an id gets 13, not the freed 12. To measure the query execution pipeline alongside inserts, uniqueness scans, updates, and deletes on a 1,000,000-row CSV table (in a temporary folder), run `PYTHONPATH=.. python3 benchmark.py`.

`PYTHONPATH=..` lets Python import `bidbms` from the parent folder without installing a package. Running `create.py` a second time raises `ValueError: Table already exists: books`, and a `data/` folder made by an earlier post's code must be deleted before running `create.py`, since its system tables (`_structure.csv`, `_keys.csv`, `_sequences.csv`) don't match this version.

## Engine API

`bidbms` exposes `BIDBMS`, `Column`, `Query`, `Sequence`, `IntegrityError`, `ColumnType`, and `TYPES`:

| Method | Behavior |
|---|---|
| `BIDBMS(data_dir)` | Points at a database folder (`str` or `Path`) without reading or creating files yet. |
| `Column(type, *, nullable=False, default=...)` | Declares one column's canonical type string, nullability (`NOT NULL` by default), and optional default (a `Sequence`, typed literal, or `None` when `nullable=True`). A bare type string like `"text"` is shorthand for `Column("text")`. |
| `db.create_table(table, columns, *, primary_key, unique=None, foreign_keys=None)` | Takes column names mapped to canonical type strings or `Column(...)` specs, a required non-nullable `primary_key` (single column name or composite tuple), an optional `unique` list of column names or composite tuples, and an optional `foreign_keys` dict from a column to the `(table, column)` primary key it points at; creates `<table>.csv` and appends its columns to `_structure.csv` and its keys to `_keys.csv`. |
| `seq = db.create_sequence(name, *, start=1)` | Adds a named counter (`name,last_value,is_called` starting at `start,false`) to `_sequences.csv` and returns a `Sequence`. No table owns it. |
| `seq = db.sequence(name)` | Returns a `Sequence` for an existing counter without reading disk yet. |
| `seq.next()` | Advances the counter and returns its next value (`last_value` on the first call, `last_value + 1` after that). It does not look at any table. |
| `seq.current()` | Returns the last value handed out by this sequence; raises `ValueError` if it has not been called yet. |
| `seq.set(value)` | Sets the sequence's `last_value` (`is_called=true`), so `current()` returns `value` and the next `next()` returns `value + 1`. |
| `q = db.table(table)` | Returns an immutable `Query` bound to `table` without reading disk yet. |
| `q.insert(**values)` | Validates table, columns, types, and primary-key / `unique` / foreign key constraints (raising `IntegrityError` on clashes), fills each column left to a sequence default with the next free number, appends one row to `<table>.csv`, and returns it as a `dict`, filled values included. |
| `q.insert_many(rows)` | Validates an iterable of row `dict`s and all primary-key / `unique` constraints (within the batch and against existing rows) and foreign keys, fills defaults the same way with one counter write for the batch, appends all rows in one file open, and returns the `int` count inserted. |
| `q.copy_from_csv(path)` | Bulk-loads a CSV file using PostgreSQL's `COPY ... CSV` quoting rule (unquoted empty cell = `NULL`, `""` = empty text; header may omit defaulted columns) through `insert_many`, returning the `int` count inserted. |
| `q.join(table, *, on=(a, b))` / `q.left_join(...)` / `q.full_join(...)` | Records one more table and the two `table.column` names to compare, and returns a new `Query` without touching files. `join` is an inner join; `left_join` also keeps unmatched rows from the left with `NULL` on the right; `full_join` keeps unmatched rows from both sides (`right_join` is omitted because flipping table order covers it). |
| `q.where(column, op, value)` | Records a `(column, op, value)` filter (`=`, `!=`, `<`, `<=`, `>`, `>=`, `in`, `not in`, `like`, `ilike`, `is`, `is not`, `is distinct from`, `is not distinct from`) and returns a new `Query` without touching disk. |
| `q.order_by(column, direction="asc", *, nulls="last")` | Records a sort key (`"asc"` or `"desc"`, `nulls="last"` by default or `"first"`, chainable for multi-column sorting) and returns a new `Query` without touching disk. |
| `q.limit(n)` / `q.offset(n)` | Records a non-negative row limit or skip count and returns a new `Query` without touching disk. |
| `q.select(*columns)` | Records selected column names (or `"*"` for all columns) and returns a new `Query` without touching disk. Required before `.all()`, `.first()`, `.sql()`, and `.explain()`. |
| `q.sql(*, count=False)` | Formats the query's attributes as a `SELECT` (or `SELECT COUNT(*)` when `count=True`) in a `(sql_string, params)` tuple, for reading, without touching disk. Nothing runs it. |
| `q.explain(*, analyze=False, count=False)` | Builds and formats the iterator-model query plan (root node at top, `Scan` at bottom). With `analyze=True`, executes the plan and reports actual `rows`, `loops`, `buffered`, `skipped`, `bytes`, and `time` per node. |
| `q.all()` / `q.first()` | Builds and executes the query plan (`Scan`, a `NestedLoopJoin` for each join → `Filter` → `Sort` → `Offset` → `Limit` → `Project`) via `bidbms/executor.py`, returning all matching rows as `dict`s (or the first row / `None` for `.first()`). |
| `q.count()` | Builds and executes the aggregate plan (`Scan`, a `NestedLoopJoin` for each join → `Filter` → `Count`), pulling every matching row into one integer counter without buffering rows or projecting columns. |
| `q.update(**values)` / `q.update_all(**values)` | Validates filters, values, and affected primary-key / `unique` constraints (`IntegrityError` on clashes), streams rows into a temp file, flushes, checks foreign keys in both directions, copies permissions, swaps with `os.replace`, and returns the matched row count. |
| `q.delete()` / `q.delete_all()` | Validates filters, streams non-matching rows (or header only) into a temp file, flushes, refuses (`IntegrityError`) if a foreign key in another table still points at a deleted row, copies permissions, swaps with `os.replace`, and returns the deleted row count. |

Notes:

- Table and column names use lowercase letters, digits, and underscores, starting with a letter, and cannot be Python keywords.
- `_structure`, `_keys`, and `_sequences` can be queried with `db.table(...)` and cannot be modified directly.
- Every table must declare a non-nullable `primary_key` (single column or composite tuple). `_structure.csv` holds `table,column,type,nullable,default` (unquoted empty cell for no default, `null` for `default=None`, `nextval(<sequence>)` for a sequence, a SQL single-quoted string literal such as `''` or `'null'` for text defaults, or the type's canonical CSV value for other types), and `_keys.csv` holds every key, one row per column: `table,constraint,kind,position,column,ref_table,ref_column`. A table's primary key is constraint 1 with kind `primary`, each `unique` rule after it has kind `unique` (any key containing a `NULL` is never a duplicate), each foreign key after those has kind `foreign` and is the only kind to fill `ref_table` and `ref_column`, and `position` gives a column's place in its key. If the primary key is one column filled from a sequence, `create_table` requires a `unique` rule on other columns (a rule that includes the filled column is unique because of the sequence alone).
- `IntegrityError` (a `ValueError` subclass, named after PEP 249's exception) is raised when an `insert`, `insert_many`, `update`, or `update_all` violates a `NOT NULL`, primary key, `unique`, or foreign key constraint, and when a `delete` or `delete_all` violates a foreign key constraint.
- A foreign key is a column whose value, unless `NULL`, is the primary key of a row in another table, declared as `foreign_keys={"book_id": ("books", "id")}`. The table it points at (the referenced table) must already exist, the column must be that table's whole primary key, and the two columns must share a type, so a table cannot point at itself and a foreign key is one column. A write that gives a foreign key a value with no row in the referenced table is refused (`Foreign key constraint failed: loans.book_id=99 has no row in books`), after one read of that table for each foreign key. A delete, or an update that changes a primary key, is refused while a foreign key in a referencing table holds that key (`Foreign key constraint failed: loans.friend_id=1 still points at a row in friends`), after one read of each referencing table. PostgreSQL gives the same answers for `ON DELETE RESTRICT ON UPDATE RESTRICT`; there is no `CASCADE` or `SET NULL`. A `NULL` foreign key is not checked, an update that matches no row checks nothing, and a repeated key is reported before a broken foreign key.
- Columns are `NOT NULL` by default, and nullable is separate from optional: `Column("date", nullable=True)` requires an explicit value (including `None`) on insert unless `default=None` is also declared. On disk, CSV uses PostgreSQL's `COPY ... CSV` rule: an unquoted empty cell is `NULL`, `""` is empty text, and all other cells use minimal quoting (read via `csv.QUOTE_NOTNULL` with exact column-count checks).
- Comparisons against a `NULL` cell evaluate to `NULL` (dropped by `WHERE`, including `!=` and non-empty `not in`; empty `not in []` makes no comparison and keeps `NULL` rows). Comparing with `None` using `=`, `!=`, `<`, `<=`, `>`, `>=`, `like`, `ilike`, or placing `None` in an `in`/`not in` list raises `ValueError` (both at execution and in `.sql()`). Use `is` / `is not` (taking only `None`) or `is distinct from` / `is not distinct from` (taking either a typed value or `None`). Sorting places `NULLS LAST` in both `ASC` and `DESC` by default (`nulls="first"` overrides, and `.sql()` always prints `NULLS LAST` / `NULLS FIRST`).
- Sequences live in `_sequences.csv` (`name,last_value,is_called`), and a sequence is never a key. A sequence default hands out the next free number at or after its next candidate (`last_value + 1` once called, `last_value` before the first call): the insert's one read of the table, which checks keys, also collects the numbers the column already holds at or above that candidate, and filling skips them. A value you supply is checked only by the keys and never moves the counter. A refused write leaves the counter alone. The counter is written with `os.replace` before rows are appended, so a crash in between leaves a gap, never a repeated number.
- A join adds a table to a query, as in `db.table("loans").join("books", on=("loans.book_id", "books.id"))`. `on` names one column of the new table and one column of a table already in the query, in either order, and the two must share a type. From the first join on, every column in `.select(...)`, `.where(...)`, and `.order_by(...)` and every key of a returned row is named `table.column`, and `.select("*")` returns every column of every table in the order the tables were joined. `.join(...)` is an inner join, which returns a row for each pair of rows whose two columns are equal. `.left_join(...)` also returns each row so far that matched nothing, once, with `NULL` in the new table's columns, so those columns are nullable in a joined row whatever their own table says. `.full_join(...)` keeps unmatched rows from both sides, padding the missing side with `NULL` and marking both sides nullable (`.right_join(...)` is intentionally omitted — flip the table order with `.left_join(...)`). A `NULL` in a join column equals nothing, including another `NULL`. Joins run in the order given, each as a nested loop join. For each row so far, the new table's file is read again from the start, so `explain(analyze=True)` shows that table's `Scan` with `loops` (how many times it was opened) and with `rows` and `bytes` added up over every loop. A table is in a query once, so there are no self-joins or table aliases, and a join compares one pair of columns for equality.
- Query building (`db.table`, `.join`, `.left_join`, `.full_join`, `.where`, `.order_by`, `.limit`, `.offset`, `.select`, `repr(q)`, `q.sql()`) touches zero files; validation runs when a terminal method executes.
- `bidbms/executor.py` holds the query planner and iterator-model plan nodes (`Scan`, `NestedLoopJoin`, `Filter`, `Sort`, `Offset`, `Limit`, `Project`, `Count`, `Analyze`) plus the plain-function `OPERATORS` and three-valued `NULLABLE_OPERATORS` registries (`=`, `!=`, `<`, `<=`, `>`, `>=`, `in`, `not in`, `like`, `ilike`, `is`, `is not`, `is distinct from`, `is not distinct from`). Every node exposes `open()`, `next()`, and `close()`. `Scan` prunes unused columns early and tracks bytes read from the CSV file; `Sort` and `Count` are blocking nodes that pull every matching row before returning their first result.
- `.insert(...)`, `.insert_many(...)`, `.update_all(...)`, and `.delete_all()` refuse any `.where(...)`; `.update(...)` and `.delete()` require at least one `.where(...)`. All write methods and `.count()` refuse `.select(...)`, `.order_by(...)`, `.limit(...)`, and `.offset(...)`, and all write methods refuse `.join(...)`, `.left_join(...)`, and `.full_join(...)`.
- `.all()`, `.first()`, `.sql()`, and `.explain()` require `.select(...)` (pass `.select("*")` for all columns) unless `count=True`.
- `.sql()` writes table and column names as given, not checked against `_structure.csv` or quoted, so a name that is an SQL keyword, such as `table` or `order`, gives SQL that PostgreSQL and SQLite reject.
- Strict scalar types live in `bidbms/types.py` (`ColumnType` registry `TYPES`):
  - `"int"`: signed 64-bit integer (`[-2^63, 2^63 - 1]`), rejecting `bool`.
  - `"text"`: full UTF-8 string (`str`), case-sensitive, no `VARCHAR(n)` or `CHAR(n)`.
  - `"bool"`: Python `bool`, stored as `true`/`false` in CSV (also used for `_sequences.is_called`).
  - `"float"`: finite 64-bit IEEE-754 `float` (rejects `NaN`, `Infinity`, `int`, and `bool`).
  - `"decimal"`: exact base-10 `Decimal` within fixed 16-byte bounds (96-bit unsigned mantissa, scale `0..28`), preserving scale (`4.50` stays `4.50` while comparing equal to `4.5`), rejecting raw `float`, `int`, `NaN`, and `Infinity`.
  - `"date"`: calendar `date` (`YYYY-MM-DD`), rejecting `datetime`.
  - `"instant"`: timezone-aware `datetime` normalized to UTC (`...Z` in CSV), rejecting naive `datetime`s.
- Terminal methods raise `FileNotFoundError` if `_structure.csv` does not exist yet.

## Tests

Run the unit test suite from the repository root (all tests run in temporary folders):

```sh
python3 -m unittest discover -s tests
```

`python3 -m conformance` runs the same cases on bidbms, SQLite and PostgreSQL, and reports where bidbms answers differently, with PostgreSQL as the reference. A case is data written against the API, so it can exist before bidbms can run it. [conformance/README.md](conformance/README.md) says what "the same answer" means, and [conformance/DIFFERENCES.md](conformance/DIFFERENCES.md) lists each difference the suite has found and why it is there.

## Benchmarks

`python3 -m bench` times bidbms against SQLite, and PostgreSQL when it's running, from 1,000 to 1,000,000 rows, and checks every answer. [bench/README.md](bench/README.md) says what is measured and how it's kept fair.

## Contributing and license

Pull requests are not accepted for this repository.

Licensed under the [PolyForm Noncommercial License 1.0.0](LICENSE) (`PolyForm-Noncommercial-1.0.0`).
