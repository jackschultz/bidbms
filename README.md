# bidbms

`bidbms` (Bigish Database Management System) is a database management system built step by step in Python for the databases series on [bigishdata.com](https://bigishdata.com). It is written for learning how databases work, not for storing real data.

Requires Python 3.9 or newer, using only the standard library.

## Posts

`main` tracks the newest post in the series. Check out a post's tag (`git checkout <tag>`) to see the code as that post left it.

| Post | Tag | What it adds |
|---|---|---|
| [What is a database?](https://bigishdata.com/2026/11/what-is-a-database/) | `what-is-a-database` | CSV tables, `_structure.csv`, typed inserts, and sequential-scan reads |
| [Updates and deletes](https://bigishdata.com/2026/12/updates-and-deletes/) | `updates-and-deletes` | `update`, `delete`, `update_all`, `delete_all`, `insert_many`, temp-file rewrite with `os.replace`, and 1M-row benchmark |
| [Building a Query Builder in Python (Query Objects, Lazy Validation & .sql())](https://www.youtube.com/watch?v=BNIsLAXtxZM) | `query-builders` | Immutable `Query` from `db.table(name)` for every read and write, required `select()`, validation deferred to terminal calls, and `Query.sql()` |
| [Uniqueness and Primary Keys: How Databases Tell Rows Apart](https://www.youtube.com/watch?v=rNRBXfsFEKg) | `what-is-a-primary-key` | Required `primary_key`, `unique` rules, `_keys.csv`, `IntegrityError` on every insert and update, updatable key columns, and the 1M-row uniqueness-scan benchmark |
| [How Auto-Increment IDs Work (and Building Database Sequences From Scratch)](https://www.youtube.com/watch?v=DORlyRXJVN4) | `boring-ids-and-sequences` | Standalone `Sequence` class (`next`, `current`, `set`), `_sequences.csv` (`name,last_value,is_called`), column `defaults` in `_structure.csv`, sequenced-PK uniqueness safeguard, zero burned IDs on failed writes, and single-scan taken-ID skipping |

## Quick start

```sh
git clone https://github.com/jackschultz/bidbms.git
cd bidbms/library-app
PYTHONPATH=.. python3 create.py
PYTHONPATH=.. python3 query.py
PYTHONPATH=.. python3 update.py
PYTHONPATH=.. python3 query.py
```

`create.py` creates `data/_structure.csv`, `data/_keys.csv`, `data/_sequences.csv`, and `data/books.csv` beside `library-app/`. It creates the `item_numbers` sequence and a `books` table whose `id` takes its default from it (`defaults={"id": item_numbers, "copy": 1, "lent_at": ""}`), keeps `unique=[("title", "author", "copy")]`, and loads twelve book copies from `library-app/books.csv` without giving them ids. `data/` is gitignored and does not have to live inside the repository — pass any folder path to `BIDBMS(...)`. `query.py` checks which Haruki Murakami books are at home and when the lent-out copy is due:

```text
At home: The Wind-Up Bird Chronicle (1994)
Lent out: Kafka on the Shore (due 2026-12-12)
At home: Killing Commendatore (2017)
```

`update.py` marks *Kafka on the Shore* (`id=6`) returned, lends out both copies of *Lonesome Dove*, returns copy 2 (`id=2`), and deletes *The Unconsoled* (`id=12`), after which `query.py` shows all three Murakami books at home. `item_numbers` stays at `last_value=12, is_called=true`: `current()` returns 12 and the next book left without an id gets 13, not the freed 12. To measure inserts, uniqueness scans, updates, and deletes on a 1,000,000-row CSV table (in a temporary folder), run `PYTHONPATH=.. python3 benchmark.py`.

`PYTHONPATH=..` lets Python import `bidbms` from the parent folder without installing a package. Running `create.py` a second time raises `ValueError: Table already exists: books`, and a `data/` folder made by an earlier post's code must be deleted before running `create.py`, since its system tables (`_structure.csv`, `_keys.csv`, `_sequences.csv`) don't match this version.

## Engine API

`bidbms/engine.py` exposes `BIDBMS`, `Query`, `Sequence`, and `IntegrityError`:

| Method | Behavior |
|---|---|
| `BIDBMS(data_dir)` | Points at a database folder (`str` or `Path`) without reading or creating files yet. |
| `db.create_table(table, columns, *, primary_key, unique=None, defaults=None)` | Takes column names mapped to `int` or `str`, a required `primary_key` (single column name or composite tuple), an optional `unique` list of column names or composite tuples, and optional `defaults` mapping column names to sequences or literal `int`/`str` values; creates `<table>.csv` and appends its columns (with any `nextval(<sequence>)`, integer, or single-quoted string default) to `_structure.csv` and its keys to `_keys.csv`. |
| `seq = db.create_sequence(name, *, start=1)` | Adds a named counter (`name,last_value,is_called` starting at `start,false`) to `_sequences.csv` and returns a `Sequence`. No table owns it. |
| `seq = db.sequence(name)` | Returns a `Sequence` for an existing counter without reading disk yet. |
| `seq.next()` | Advances the counter and returns its next value (`last_value` on the first call, `last_value + 1` after that). It does not look at any table. |
| `seq.current()` | Returns the last value handed out by this sequence; raises `ValueError` if it has not been called yet. |
| `seq.set(value)` | Sets the sequence's `last_value` (`is_called=true`), so `current()` returns `value` and the next `next()` returns `value + 1`. |
| `q = db.table(table)` | Returns an immutable `Query` bound to `table` without reading disk yet. |
| `q.insert(**values)` | Validates table, columns, types, and primary-key / `unique` constraints (raising `IntegrityError` on clashes), fills each column left to a sequence default with the next free number, appends one row to `<table>.csv`, and returns it as a `dict`, filled values included. |
| `q.insert_many(rows)` | Validates an iterable of row `dict`s and all primary-key / `unique` constraints (within the batch and against existing rows), fills defaults the same way with one counter write for the batch, appends all rows in one file open, and returns the `int` count inserted. |
| `q.where(column, "=", value)` | Records a `(column, op, value)` filter and returns a new `Query` without touching disk. |
| `q.select(*columns)` | Records selected column names (or `"*"` for all columns) and returns a new `Query` without touching disk. Required before `.all()` and `.sql()`. |
| `q.sql()` | Formats the query's attributes as a `SELECT` in a `(sql_string, params)` tuple, for reading, without touching disk. Nothing runs it. |
| `q.all()` | Reads schema metadata, validates table, columns, operators, and types, scans `<table>.csv`, filters matching rows, projects `.select(...)`, and returns rows as `dict`s. |
| `q.update(**values)` / `q.update_all(**values)` | Validates filters, values, and affected primary-key / `unique` constraints (`IntegrityError` on clashes), streams rows into a temp file, flushes, copies permissions, swaps with `os.replace`, and returns the matched row count. |
| `q.delete()` / `q.delete_all()` | Validates filters, streams non-matching rows (or header only) into a temp file, flushes, copies permissions, swaps with `os.replace`, and returns the deleted row count. |

Notes:

- Table and column names use lowercase letters, digits, and underscores, starting with a letter, and cannot be Python keywords.
- `_structure`, `_keys`, and `_sequences` can be queried with `db.table(...)` and cannot be modified directly.
- Every table must declare a `primary_key` (single column or composite tuple). `_structure.csv` holds each column's type and default (blank for no default, `nextval(<sequence>)` for a sequence, an integer literal, or a SQL single-quoted string literal such as `''`), and `_keys.csv` holds every key, one row per column: `table,constraint,kind,position,column`. A table's primary key is constraint 1 with kind `primary`, each `unique` rule after it has kind `unique`, and `position` gives a column's place in its key. If the primary key is one column filled from a sequence, `create_table` requires a `unique` rule on other columns (a rule that includes the filled column is unique because of the sequence alone).
- `IntegrityError` (a `ValueError` subclass, named after PEP 249's exception) is raised when an `insert`, `insert_many`, `update`, or `update_all` would repeat a primary key or `unique` key.
- Sequences live in `_sequences.csv` (`name,last_value,is_called`), and a sequence is never a key. A sequence default hands out the next free number at or after its next candidate (`last_value + 1` once called, `last_value` before the first call): the insert's one read of the table, which checks keys, also collects the numbers the column already holds at or above that candidate, and filling skips them. A value you supply is checked only by the keys and never moves the counter. A refused write leaves the counter alone. The counter is written with `os.replace` before rows are appended, so a crash in between leaves a gap, never a repeated number.
- Query building (`db.table`, `.where`, `.select`, `repr(q)`, `q.sql()`) touches zero files; validation runs when a terminal method executes.
- `.insert(...)`, `.insert_many(...)`, `.update_all(...)`, and `.delete_all()` refuse any `.where(...)`; `.update(...)` and `.delete()` require at least one `.where(...)`.
- `.all()` and `.sql()` require `.select(...)` (pass `.select("*")` for all columns); write methods refuse `.select(...)`.
- `.sql()` writes table and column names as given, not checked against `_structure.csv` or quoted, so a name that is an SQL keyword, such as `table` or `order`, gives SQL that PostgreSQL and SQLite reject.
- `int` columns reject `bool` (`True` and `False`).
- Terminal methods raise `FileNotFoundError` if `_structure.csv` does not exist yet.

## Tests

Run the unit test suite from the repository root (all tests run in temporary folders):

```sh
python3 -m unittest discover -s tests
```

## Contributing and license

Pull requests are not accepted for this repository.

Licensed under the [PolyForm Noncommercial License 1.0.0](LICENSE) (`PolyForm-Noncommercial-1.0.0`).
