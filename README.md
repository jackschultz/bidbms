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

## Quick start

```sh
git clone https://github.com/jackschultz/bidbms.git
cd bidbms/library-app
PYTHONPATH=.. python3 create.py
PYTHONPATH=.. python3 query.py
PYTHONPATH=.. python3 update.py
PYTHONPATH=.. python3 query.py
```

`create.py` creates `data/_structure.csv`, `data/_keys.csv`, and `data/books.csv` beside `library-app/` by loading twelve book copies from `library-app/books.csv` (including two copies of *Lonesome Dove*) with `primary_key=("title", "author", "copy")`. `data/` is gitignored and does not have to live inside the repository — pass any folder path to `BIDBMS(...)`. `query.py` checks which Haruki Murakami books are at home and when the lent-out copy is due:

```text
At home: The Wind-Up Bird Chronicle (1994)
Lent out: Kafka on the Shore (due 2026-12-12)
At home: Killing Commendatore (2017)
```

`update.py` marks *Kafka on the Shore* returned, lends out both copies of *Lonesome Dove*, returns only copy 2 by its primary key, and deletes *The Unconsoled* (donated), after which `query.py` shows all three Murakami books at home. To measure uniqueness scans, updates, and deletes on a 1,000,000-row CSV table (in a temporary folder), run `PYTHONPATH=.. python3 benchmark.py`.

`PYTHONPATH=..` lets Python import `bidbms` from the parent folder without installing a package. Running `create.py` a second time raises `ValueError: Table already exists: books`, and a `data/` folder made by an earlier post's code has no `_keys.csv` and must be deleted before running `create.py`.

## Engine API

`bidbms/engine.py` exposes `BIDBMS`, `Query`, and `IntegrityError`:

| Method | Behavior |
|---|---|
| `BIDBMS(data_dir)` | Points at a database folder (`str` or `Path`) without reading or creating files yet. |
| `db.create_table(table, columns, *, primary_key, unique=None)` | Takes column names mapped to `int` or `str`, a required `primary_key` (single column name or composite tuple), and optional `unique` list of single column names or composite tuples; creates `<table>.csv`, appends its columns to `_structure.csv`, and appends its keys to `_keys.csv`. |
| `q = db.table(table)` | Returns an immutable `Query` bound to `table` without reading disk yet. |
| `q.insert(**values)` | Validates table, columns, types, and primary-key / `unique` constraints (raising `IntegrityError` on clashes), appends one row to `<table>.csv`, and returns it as a `dict`. |
| `q.insert_many(rows)` | Validates an iterable of row `dict`s and all primary-key / `unique` constraints (intra-batch and against existing rows) before writing, appends all rows in one file open, and returns the `int` count inserted. |
| `q.where(column, "=", value)` | Records a `(column, op, value)` filter and returns a new `Query` without touching disk. |
| `q.select(*columns)` | Records selected column names (or `"*"` for all columns) and returns a new `Query` without touching disk. Required before `.all()` and `.sql()`. |
| `q.sql()` | Formats the query's attributes as a `SELECT` in a `(sql_string, params)` tuple, for reading, without touching disk. Nothing runs it. |
| `q.all()` | Reads schema metadata, validates table, columns, operators, and types, scans `<table>.csv`, filters matching rows, projects `.select(...)`, and returns rows as `dict`s. |
| `q.update(**values)` / `q.update_all(**values)` | Validates filters, values, and affected primary-key / `unique` constraints (`IntegrityError` on clashes), streams rows into a temp file, flushes, copies permissions, swaps with `os.replace`, and returns the matched row count. |
| `q.delete()` / `q.delete_all()` | Validates filters, streams non-matching rows (or header only) into a temp file, flushes, copies permissions, swaps with `os.replace`, and returns the deleted row count. |

Notes:

- Table and column names use lowercase letters, digits, and underscores, starting with a letter, and cannot be Python keywords.
- `_structure` and `_keys` can be queried with `db.table(...)` and cannot be modified directly.
- Every table must declare a `primary_key` (single column or composite tuple). `_structure.csv` holds each column's type, and `_keys.csv` holds every key, one row per column: `table,constraint,kind,position,column`. A table's primary key is constraint 1 with kind `primary`, each `unique` rule after it has kind `unique`, and `position` gives a column's place in its key.
- `IntegrityError` (a `ValueError` subclass, named after PEP 249's exception) is raised when an `insert`, `insert_many`, `update`, or `update_all` would repeat a primary key or `unique` key.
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
