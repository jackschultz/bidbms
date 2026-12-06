# bidbms

`bidbms` (Bigish Database Management System) is a database management system built step by step in Python for the databases series on [bigishdata.com](https://bigishdata.com). It is written for learning how databases work, not for storing real data.

Requires Python 3.9 or newer, using only the standard library.

## Posts

`main` tracks the newest post in the series. Check out a post's tag (`git checkout <tag>`) to see the code as that post left it.

| Post | Tag | What it adds |
|---|---|---|
| [What is a database?](https://bigishdata.com/2026/11/what-is-a-database/) | `what-is-a-database` | CSV tables, `_structure.csv`, typed inserts, and sequential-scan reads |
| [Updates and deletes](https://bigishdata.com/2026/12/updates-and-deletes/) | `updates-and-deletes` | `update`, `delete`, `update_all`, `delete_all`, `insert_many`, temp-file rewrite with `os.replace`, and 1M-row benchmark |

## Quick start

```sh
git clone https://github.com/jackschultz/bidbms.git
cd bidbms/library-app
PYTHONPATH=.. python3 create.py
PYTHONPATH=.. python3 query.py
PYTHONPATH=.. python3 update.py
PYTHONPATH=.. python3 query.py
```

`create.py` creates `data/_structure.csv` and `data/books.csv` beside `library-app/` by loading eleven books from `library-app/books.csv` through `insert`. `data/` is gitignored and does not have to live inside the repository — pass any folder path to `BIDBMS(...)`. `query.py` checks which Haruki Murakami books are at home and when the lent-out copy is due:

```text
At home: The Wind-Up Bird Chronicle (1994)
Lent out: Kafka on the Shore (due 2026-12-12)
At home: Killing Commendatore (2017)
```

`update.py` marks *Kafka on the Shore* returned, lends out *Lonesome Dove*, and deletes *The Unconsoled* (donated), after which `query.py` shows all three Murakami books at home. To measure updating and deleting one row in a 1,000,000-row CSV table (in a temporary folder), run `PYTHONPATH=.. python3 benchmark.py`.

`PYTHONPATH=..` lets Python import `bidbms` from the parent folder without installing a package. Running `create.py` a second time raises `ValueError: Table already exists: books`; delete `data/` to start fresh.

## Engine API

`bidbms/engine.py` exposes `BIDBMS`:

| Method | Behavior |
|---|---|
| `BIDBMS(data_dir)` | Points at a database folder (`str` or `Path`) without reading or creating files yet. |
| `db.create_table(table, columns)` | Takes a mapping of column names to `int` or `str`, creates `<table>.csv` with its header row, and appends its columns to `_structure.csv` (creating the folder and structure table if needed). |
| `db.insert(table, **values)` | Validates all columns and types, appends one row to `<table>.csv`, and returns it as a `dict`. |
| `db.insert_many(table, rows)` | Validates an iterable of row `dict`s before writing, appends all rows in one file open, and returns the `int` count inserted. |
| `db.find_by(table, **filters)` | Scans `<table>.csv`, verifies its header against `_structure.csv`, converts values to their column types, and returns matching rows as `dict`s. With no filters, returns every row. |
| `db.update(table, *, where, values)` | Requires non-empty `where` and `values` dicts, streams updated rows into a temporary file in `data_dir`, flushes, copies permissions, swaps with `os.replace`, and returns the matched row count. |
| `db.update_all(table, **values)` | Updates every row in `<table>.csv` through the same temp-file rewrite and returns the matched row count. |
| `db.delete(table, **filters)` | Requires at least one filter, streams remaining rows into a temporary file in `data_dir`, flushes, copies permissions, swaps with `os.replace`, and returns the deleted row count. |
| `db.delete_all(table)` | Removes every row from `<table>.csv` (keeping the header) through the same temp-file rewrite and returns the deleted row count. |

Notes:

- Table and column names use lowercase letters, digits, and underscores, starting with a letter, and cannot be Python keywords.
- `_structure` can be read with `find_by("_structure", ...)` and cannot be modified directly.
- `update(...)` and `delete(...)` require at least one filter; full-table changes require calling `update_all(...)` or `delete_all(...)` explicitly.
- `int` columns reject `bool` (`True` and `False`).
- Reading or modifying a table raises `FileNotFoundError` if `_structure.csv` does not exist yet.

## Tests

Run the unit test suite from the repository root (all tests run in temporary folders):

```sh
python3 -m unittest discover -s tests
```

## Contributing and license

Pull requests are not accepted for this repository.

Licensed under the [PolyForm Noncommercial License 1.0.0](LICENSE) (`PolyForm-Noncommercial-1.0.0`).
