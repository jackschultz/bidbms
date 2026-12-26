# bidbms-python

A database written in Python, to learn how databases work. It's built one video at a time in the databases series on [bigishdata.com](https://bigishdata.com), and every video's code is here as it was in that video.

It needs Python 3.13 or newer, and nothing else. It's for reading and changing, not for storing real data.

## The videos

A tag is the code as a video leaves it, and has the video's number. `git checkout 07-query-execution-pipeline` goes to one, and `git switch main` comes back. To see what a video changed, compare it with the one before: `git diff 06-boring-ids-and-sequences 07-query-execution-pipeline`.

| # | Video | Tag | What it adds |
|---|---|---|---|
| 1 | [Is a CSV file a database?](https://www.youtube.com/watch?v=aVkDcTHqw9k) | `01-what-is-a-database` | Tables as CSV files, a `_structure.csv` that says what each column holds, inserts that check it, and reads that go through every row |
| 2 | [Updates, deletes, and why databases don't use CSVs](https://www.youtube.com/watch?v=9sCSidH9TrI) | `02-updates-and-deletes` | `update` and `delete`, which write the whole file again and swap it in, and a benchmark on a million rows |
| 3 | [How apps talk to databases (drivers, query builders, ORMs & SQL)](https://www.youtube.com/watch?v=gNsodtuk1hg) | No new code | The ways an app can ask for rows, and why ours is a query builder |
| 4 | [Building a Query Builder in Python (Query Objects, Lazy Validation & .sql())](https://www.youtube.com/watch?v=BNIsLAXtxZM) | `04-query-builders` | `Query`, which every read and write starts from. Nothing runs until a call at the end, and `.sql()` prints it as SQL |
| 5 | [Uniqueness and Primary Keys -- How Databases Tell Rows Apart](https://www.youtube.com/watch?v=rNRBXfsFEKg) | `05-what-is-a-primary-key` | A primary key in every table, `unique` keys, and an `IntegrityError` for a row that repeats one |
| 6 | [Why Every Database Table Starts With id = 1, 2, 3 (Sequences Explained)](https://www.youtube.com/watch?v=DORlyRXJVN4) | `06-boring-ids-and-sequences` | `Sequence`, a counter that fills in a column by default |
| 7 | [How a Database Executes a Query](https://www.youtube.com/watch?v=BB13SBSUTt4) | `07-query-execution-pipeline` | A query runs as a tree of nodes that pull 1 row at a time: `Scan`, `Filter`, `Sort`, `Limit` and `Project`. `explain()` shows the tree |
| 8 | [Why Database Data Types Are So Messy](https://www.youtube.com/watch?v=WHWrpGGfU1Q) | `08-data-types` | 7 types, each with what it takes, how it's written to CSV and how it sorts |
| 9 | [How NULL Works in a Database](https://www.youtube.com/watch?v=nm5THnsSIcE) | `09-null-values` | `NULL`, in columns that allow it, in comparisons, in sorting and in CSV files |
| 10 | [What Is a Foreign Key?](https://www.youtube.com/watch?v=jgXEuW6DgpI) | `10-foreign-keys` | A column that has to point at a row of another table, checked from both sides |
| 11 | [How a Database Joins Two Tables](https://www.youtube.com/watch?v=7TuQA2O3kS4) | `11-joins` | `join`, `left_join` and `full_join`, run by a `NestedLoopJoin` node |
| 12 | [How GROUP BY Works Inside a Database](https://www.youtube.com/watch?v=Lw3MNZHe56w) | `12-group-by` | `group_by` and `aggregate`, run by a `HashAggregate` node with an entry for each group, and `having` |
| 13 | [How AND and OR Work Together in SQL](https://www.youtube.com/watch?v=5p3b5KBYrbo) | `13-sql-and-or` | `any_of` and `all_of`, and conditions kept as a tree |
| 14 | [What Are SQL Subqueries, and Do You Need Them?](https://www.youtube.com/watch?v=7mRhJOW6j6I) | `14-subqueries` | A query as a value, as a list, or in place of a table |

The first 11 are also tagged without a number, such as `joins`, since their videos link there.

## Quick start

```sh
git clone https://github.com/jackschultz/bidbms-python.git
cd bidbms-python/library-app
PYTHONPATH=.. python3 create.py
PYTHONPATH=.. python3 query.py
PYTHONPATH=.. python3 update.py
PYTHONPATH=.. python3 query.py
```

`create.py` creates `data/_structure.csv`, `data/_keys.csv`, `data/_sequences.csv`, and a CSV file for each table beside `library-app/`. It creates one sequence per table, named `table_column_seq` the way PostgreSQL names a serial column's sequence (`authors_id_seq`, `books_id_seq`, and so on), and seven tables: `authors`; `books` (`author_id` → `authors.id`); `copies`, one row per physical copy (`book_id` → `books.id`); `friends`; `loans` (`copy_id` → `copies.id`, `friend_id` → `friends.id`); `reads`, one row per reading attempt with a nullable `finished_at` (`book_id` → `books.id`); and `reviews`, with a nullable `rating` (`book_id` → `books.id`). It then bulk-loads each table from its CSV file in `library-app/` via `copy_from_csv(...)` without giving rows ids. `data/` is gitignored and does not have to live inside the repository — pass any folder path to `BIDBMS(...)`. `query.py` runs twelve queries: finished reads per author (`WHERE` before the groups, `HAVING` after), distinct books against copies per author across a fan-out join (`count_distinct` against `count`), pages per author, the reading log by status (`count`, `sum`, `avg`, `min`, `max`), loans per friend over a `LEFT JOIN` (`COUNT(loans.id)` against `COUNT(*)`), a whole-table aggregate over `reviews` that skips `NULL` ratings, reads per book including unread ones, a search for a word in either the title or the author's name (`any_of`), two subqueries, for the copies on the shelf and the books longer than average, and two queries used as tables, for the books longer than their own author's average and the average number of loans per friend. It then prints the first query's `explain(analyze=True)` plan.

`update.py` marks loan `#9` returned, finishes read `#4` (*The Morning Star*), adds a review rated `4.85`, lends copy `#1` to Mike (`friend_id=3`), and demonstrates two foreign key refusals: inserting a loan for a missing `copy_id=99` and deleting Sara (`id=1`) while loans still reference her. Running `query.py` again shows the changes in its groups. To measure the query execution pipeline alongside inserts, uniqueness scans, updates, and deletes on a 1,000,000-row CSV table (in a temporary folder), run `PYTHONPATH=.. python3 benchmark.py`.

`PYTHONPATH=..` lets Python import `bidbms` from the parent folder without installing a package. Running `create.py` a second time raises `ValueError: Table already exists: books`, and a `data/` folder made by an earlier video's code must be deleted before running `create.py`, since its system tables (`_structure.csv`, `_keys.csv`, `_sequences.csv`) don't match this version.

## Engine API

`bidbms` exposes `BIDBMS`, `Column`, `Query`, `Sequence`, `any_of`, `all_of`, `col`, `IntegrityError`, `ColumnType`, and `TYPES`:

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
| `q = db.table(table)` | Returns an immutable `Query` bound to `table`, a table's name or a query from `.as_table(...)`, without reading disk yet. |
| `q.as_table(name)` | Names a query so it can stand where a table goes: in `db.table(...)` and in each kind of join (below). |
| `q.insert(**values)` | Validates table, columns, types, and primary-key / `unique` / foreign key constraints (raising `IntegrityError` on clashes), fills each column left to a sequence default with the next free number, appends one row to `<table>.csv`, and returns it as a `dict`, filled values included. |
| `q.insert_many(rows)` | Validates an iterable of row `dict`s and all primary-key / `unique` constraints (within the batch and against existing rows) and foreign keys, fills defaults the same way with one counter write for the batch, appends all the rows, or none of them if the write fails part way, and returns the `int` count inserted. |
| `q.copy_from_csv(path)` | Bulk-loads a CSV file using PostgreSQL's `COPY ... CSV` quoting rule (unquoted empty cell = `NULL`, `""` = empty text; header may omit defaulted columns) through `insert_many`, returning the `int` count inserted. A cell it can't take is reported by file, line, and column. |
| `q.join(table, *, on=(a, b))` / `q.left_join(...)` / `q.full_join(...)` | Records one more table, or query from `.as_table(...)`, and the two `table.column` names to compare, and returns a new `Query` without touching files. `join` is an inner join; `left_join` also keeps unmatched rows from the left with `NULL` on the right; `full_join` keeps unmatched rows from both sides (`right_join` is omitted because flipping table order covers it). |
| `q.where(column, op, value)` | Records a `(column, op, value)` filter (`=`, `!=`, `<`, `<=`, `>`, `>=`, `in`, `not in`, `like`, `ilike`, `contains`, `icontains`, `is`, `is not`, `is distinct from`, `is not distinct from`) and returns a new `Query` without touching disk. A row must match every `.where(...)` in the query. The value has the column's own type, or is another column, as in `col("pages")`, or a query (both below). An `int` and a `Decimal` compare with each other, and a `float` only with a `float`. `contains` finds text exactly as typed, and `icontains` does too, ignoring case, so they are the ones for a search box. In a `like` or `ilike` pattern `%` is any run of characters and `_` is any one. |
| `any_of(*conditions)` / `all_of(*conditions)` | Groups conditions: a row matches `any_of(...)` when at least one of them does, and `all_of(...)` when every one does. Each condition is a `(column, op, value)` tuple or another group. Pass one group in place of the three arguments, as in `q.where(any_of(...))` or `q.having(any_of(...))`. |
| `q.group_by(*columns)` | Records the group key, once, and returns a new `Query` without touching disk. The query returns one row for each different value of these columns; all `NULL`s share one group. |
| `q.aggregate(**aggregates)` | Records named aggregates, each a function from `fn` (`from bidbms import fn`), as in `.aggregate(book_count=fn.count(), total_pages=fn.sum("pages"))`: `fn.count()` counts rows, and `count`, `count_distinct`, `sum`, `avg`, `min`, and `max` read a column. A `decimal` sum keeps every digit, and a `float` sum past the largest float raises `ValueError`. Without `.group_by(...)` every row read is one group, so the query returns one row even when no row matches. |
| `q.having(column, op, value)` | Records a filter on the grouped rows, naming a group key column or an aggregate, with the operators and groups `.where(...)` takes. Requires `.group_by(...)` or `.aggregate(...)`. |
| `q.order_by(column, direction="asc", *, nulls="last")` | Records a sort key (`"asc"` or `"desc"`, `nulls="last"` by default or `"first"`, chainable for multi-column sorting) and returns a new `Query` without touching disk. |
| `q.limit(n)` / `q.offset(n)` | Records a non-negative row limit or skip count and returns a new `Query` without touching disk. |
| `q.select(*columns)` | Records selected column names (or `"*"` for all columns) and returns a new `Query` without touching disk. Required before `.all()`, `.first()`, `.sql()`, and `.explain()`. |
| `q.sql(*, count=False)` | Formats the query's attributes as a `SELECT` (or `SELECT COUNT(*)` when `count=True`) in a `(sql_string, params)` tuple, for reading, without touching disk. Nothing runs it. |
| `q.explain(*, analyze=False, count=False)` | Builds and formats the iterator-model query plan (root node at top, `Scan` at bottom). With `analyze=True`, executes the plan and reports actual `rows`, `loops`, `buffered`, `skipped`, `bytes`, and `time` per node. |
| `q.all()` / `q.first()` | Builds and executes the query plan (`Scan`, a `NestedLoopJoin` for each join → `Filter` → `HashAggregate` and a `Filter` for `.having(...)` when grouped → `Sort` → `Offset` → `Limit` → `Project`) via `bidbms/executor.py`, returning all matching rows as `dict`s (or the first row / `None` for `.first()`). |
| `q.count()` | Builds and executes the aggregate plan (`Scan`, a `NestedLoopJoin` for each join → `Filter` → one `COUNT(*)` with no group key, shown as `Aggregate`), pulling every matching row into one counter without buffering rows or projecting columns. |
| `q.update(**values)` / `q.update_all(**values)` | Validates filters, values, and affected primary-key / `unique` constraints (`IntegrityError` on clashes), streams rows into a temp file, flushes, checks foreign keys in both directions, copies permissions, swaps with `os.replace`, and returns the matched row count. |
| `q.delete()` / `q.delete_all()` | Validates filters, streams non-matching rows (or header only) into a temp file, flushes, refuses (`IntegrityError`) if a foreign key in another table still points at a deleted row, copies permissions, swaps with `os.replace`, and returns the deleted row count. |

Notes:

- Table and column names use lowercase letters, digits, and underscores, starting with a letter, and cannot be Python keywords.
- `_structure`, `_keys`, and `_sequences` can be queried with `db.table(...)` and cannot be modified directly.
- Every table must declare a non-nullable `primary_key` (single column or composite tuple). `_structure.csv` holds `table,column,type,nullable,default` (unquoted empty cell for no default, `null` for `default=None`, `nextval(<sequence>)` for a sequence, a SQL single-quoted string literal such as `''` or `'null'` for text defaults, or the type's canonical CSV value for other types), and `_keys.csv` holds every key, one row per column: `table,constraint,kind,position,column,ref_table,ref_column`. A table's primary key is constraint 1 with kind `primary`, each `unique` rule after it has kind `unique` (any key containing a `NULL` is never a duplicate), each foreign key after those has kind `foreign` and is the only kind to fill `ref_table` and `ref_column`, and `position` gives a column's place in its key. If the primary key is one column filled from a sequence, `create_table` requires a `unique` rule on other columns (a rule that includes the filled column is unique because of the sequence alone).
- `IntegrityError` (a `ValueError` subclass, named after PEP 249's exception) is raised when an `insert`, `insert_many`, `update`, or `update_all` violates a `NOT NULL`, primary key, `unique`, or foreign key constraint, and when a `delete` or `delete_all` violates a foreign key constraint.
- A foreign key is a column whose value, unless `NULL`, is the primary key of a row in another table, declared as `foreign_keys={"book_id": ("books", "id")}`. The table it points at (the referenced table) must already exist, the column must be that table's whole primary key, and the two columns must share a type, so a table cannot point at itself and a foreign key is one column. A write that gives a foreign key a value with no row in the referenced table is refused (`Foreign key constraint failed: loans.book_id=99 has no row in books`), after one read of that table for each foreign key. A delete, or an update that changes a primary key, is refused while a foreign key in a referencing table holds that key (`Foreign key constraint failed: loans.friend_id=1 still points at a row in friends`), after one read of each referencing table. PostgreSQL gives the same answers for `ON DELETE RESTRICT ON UPDATE RESTRICT`; there is no `CASCADE` or `SET NULL`. A `NULL` foreign key is not checked, an update that matches no row checks nothing, and a repeated key is reported before a broken foreign key.
- Columns are `NOT NULL` by default, and nullable is separate from optional: `Column("date", nullable=True)` requires an explicit value (including `None`) on insert unless `default=None` is also declared. On disk, CSV uses PostgreSQL's `COPY ... CSV` rule: an unquoted empty cell is `NULL`, `""` is empty text, and all other cells use minimal quoting (read via `csv.QUOTE_NOTNULL` with exact column-count checks).
- Comparisons against a `NULL` cell evaluate to `NULL` (dropped by `WHERE`, including `!=` and non-empty `not in`; empty `not in []` makes no comparison and keeps `NULL` rows). Comparing with `None` using `=`, `!=`, `<`, `<=`, `>`, `>=`, `like`, `ilike`, `contains`, `icontains`, or placing `None` in an `in`/`not in` list raises `ValueError` (both at execution and in `.sql()`). Use `is` / `is not` (taking only `None`) or `is distinct from` / `is not distinct from` (taking either a typed value or `None`). Sorting places `NULLS LAST` in both `ASC` and `DESC` by default (`nulls="first"` overrides, and `.sql()` always prints `NULLS LAST` / `NULLS FIRST`).
- `.where(...)` calls are joined by `AND`, and `any_of(...)` is how to write `OR`. This keeps loans that are still out and were either lent before October or lent to friend 2:

  ```python
  from bidbms import all_of, any_of

  db.table("loans").where("returned_at", "is", None).where(
      any_of(("lent_at", "<", date(2026, 10, 1)), ("friend_id", "=", 2))
  )
  # WHERE returned_at IS NULL AND (lent_at < ? OR friend_id = ?)
  ```

  Inside `any_of(...)`, `all_of(...)` holds conditions that must match together: `any_of(all_of(a, b), all_of(c, d))` is `(a AND b) OR (c AND d)`. For a list built in code, unpack it: `any_of(*[("title", "icontains", word) for word in words])`. A group needs at least one condition. There is no `.or_where(...)`, since a chain of `AND` and `OR` calls doesn't show which belong together. A comparison with a `NULL` cell matches nothing, so in `any_of(...)` that row is kept only if another condition matches it.
- A query can stand in a condition where a value or a list goes, which SQL calls a subquery. It must select one column. For `in` and `not in` it is a list, and for any other operator it is one value:

  ```python
  lent_out = db.table("loans").where("returned_at", "is", None).select("copy_id")
  db.table("copies").where("id", "not in", lent_out)
  # WHERE id NOT IN (SELECT copy_id FROM loans WHERE returned_at IS NULL)

  average = db.table("books").aggregate(average=fn.avg("pages")).select("average")
  db.table("books").where("pages", ">", average)
  # WHERE pages > (SELECT AVG(pages) AS average FROM books)
  ```

  Pass the query itself, without `.all()` or `.first()`. It can join, group, sort, take a `.limit(...)`, and hold another query in its own conditions. It works in `.where(...)`, `.having(...)`, `any_of(...)`, `all_of(...)`, `.update(...)`, and `.delete()`. It runs once, before the outer query reads a row, so it can't name a column of the outer query, and `.explain()` shows it as `Subquery 1` under its `Filter`. As one value, more than one row raises `ValueError`, and no row is `NULL`, which matches nothing. `not in` refuses a query whose column can hold `NULL`, since a single `NULL` in the list would match no rows at all: add `.where(column, "is not", None)` to that query.
- A query can also stand where a table goes, once `.as_table(name)` names it. Its columns are the ones it selects, so it needs a `.select(...)`, and in a join they are `name.column`. A column it selected as `authors.id` is `id` there, so `name.id`, as in SQL. `col(column)` on the right side of a condition is another column of the same row, where a plain string is text:

  ```python
  from bidbms import col, fn

  per_author = (
      db.table("books").group_by("author_id").aggregate(average=fn.avg("pages"))
      .select("author_id", "average").as_table("per_author")
  )
  longer = (
      db.table("books").join(per_author, on=("books.author_id", "per_author.author_id"))
      .where("books.pages", ">", col("per_author.average"))
  )
  # FROM books JOIN (SELECT author_id, AVG(pages) AS average FROM books GROUP BY author_id)
  #   AS per_author ON books.author_id = per_author.author_id
  # WHERE books.pages > per_author.average

  per_friend = (
      db.table("loans").group_by("friend_id").aggregate(loan_count=fn.count())
      .select("loan_count").as_table("per_friend")
  )
  db.table(per_friend).aggregate(average=fn.avg("loan_count"))  # an average of counts
  ```

  With no join its columns are bare, like any table's (`loan_count` above). The query inside can read the same tables as the one around it, and can itself read from a named query. In a join it runs once and keeps its rows in memory, which `.explain(analyze=True)` shows as `buffered`. It can't be written to. `col(...)` works in `.where(...)`, `.having(...)`, `any_of(...)`, and `all_of(...)`, with every comparison (`=`, `!=`, `<`, `<=`, `>`, `>=`, `is distinct from`, `is not distinct from`), and the two columns must share a type or be an `int` and a `decimal`.
- Sequences live in `_sequences.csv` (`name,last_value,is_called`), and a sequence is never a key. A sequence default hands out the next free number at or after its next candidate (`last_value + 1` once called, `last_value` before the first call): the insert's one read of the table, which checks keys, also collects the numbers the column already holds at or above that candidate, and filling skips them. A value you supply is checked only by the keys and never moves the counter. A refused write leaves the counter alone. The counter is written with `os.replace` before rows are appended, so a crash in between leaves a gap, never a repeated number.
- A join adds a table to a query, as in `db.table("loans").join("books", on=("loans.book_id", "books.id"))`. `on` names one column of the new table and one column of a table already in the query, in either order, and the two must share a type, or be an `int` and a `decimal`. From the first join on, every column in `.select(...)`, `.where(...)`, and `.order_by(...)` and every key of a returned row is named `table.column`, and `.select("*")` returns every column of every table in the order the tables were joined. `.join(...)` is an inner join, which returns a row for each pair of rows whose two columns are equal. `.left_join(...)` also returns each row so far that matched nothing, once, with `NULL` in the new table's columns, so those columns are nullable in a joined row whatever their own table says. `.full_join(...)` keeps unmatched rows from both sides, padding the missing side with `NULL` and marking both sides nullable (`.right_join(...)` is intentionally omitted — flip the table order with `.left_join(...)`). `.where(...)` runs after the join, so on friends left joined to loans, `.where("loans.returned_at", "is", None)` drops a friend whose loans are all returned. To keep every friend, filter the loans first and left join that query: `db.table("loans").where("returned_at", "is", None).select("id", "friend_id").as_table("out_now")`. A `NULL` in a join column equals nothing, including another `NULL`. Joins run in the order given, each as a nested loop join. For each row so far, the new table's file is read again from the start, so `explain(analyze=True)` shows that table's `Scan` with `loops` (how many times it was opened) and with `rows` and `bytes` added up over every loop. A name is in a query once, so a table joins itself as a named query (`db.table("loans").select("*").as_table("earlier")`), and a join compares one pair of columns for equality.
- A grouped query (`.group_by(...)`, `.aggregate(...)`, or both) runs as a `HashAggregate` node, which reads every row from below, puts each in a hash table keyed by the group key, keeps one accumulator per aggregate for each group, and returns one row per group, so it is blocking like `Sort`. `.where(...)` filters the rows read before grouping and `.having(...)` filters the groups after. `.select(...)`, `.having(...)`, and `.order_by(...)` can name only the group key and the aggregate names; any other column is refused with `must appear in group_by() or be used in aggregate()`, since it can hold many values within one group. In a join the group key and aggregated columns are named `table.column`, and aggregate names stay bare. Every aggregate except `COUNT(*)` skips `NULL`. Counts are `int`. `sum` and `avg` are `float` for a `float` column and `decimal` for an `int` or `decimal` column, as PostgreSQL answers `numeric` for `bigint` and `numeric`, since a sum of 64-bit ints can outgrow 64 bits; `avg` rounds the way PostgreSQL rounds numeric division, to at least 16 significant digits, so the average of `1`, `2`, and `2` is `Decimal("1.6666666666666667")`. `min` and `max` keep the column's type and refuse `bool`. `explain()` names the node `HashAggregate (by=...; ...)` with a group key and `Aggregate (...)` without one, as PostgreSQL does. Each aggregate function is an accumulator class in `bidbms/aggregates.py` with `step(value)` and `finalize()`.
- Query building (`db.table`, `.join`, `.left_join`, `.full_join`, `.where`, `.group_by`, `.aggregate`, `.having`, `.order_by`, `.limit`, `.offset`, `.select`, `repr(q)`, `q.sql()`) touches zero files; validation runs when a terminal method executes.
- `bidbms/executor.py` holds the query planner and iterator-model plan nodes (`Scan`, `QueryRows`, `NestedLoopJoin`, `Filter`, `Subquery`, `HashAggregate`, `Sort`, `Offset`, `Limit`, `Project`, `Analyze`). `bidbms/conditions.py` holds what `.where(...)` and `.having(...)` test: the groups, the plain-function `OPERATORS` and three-valued `NULLABLE_OPERATORS`, the checks on each condition, and the SQL text that `.sql()` and `.explain()` print. Every node exposes `open()`, `next()`, and `close()`. `Scan` prunes unused columns early and tracks bytes read from the CSV file; `Sort` and `HashAggregate` are blocking nodes that pull every matching row before returning their first result.
- `.insert(...)`, `.insert_many(...)`, `.update_all(...)`, and `.delete_all()` refuse any `.where(...)`; `.update(...)` and `.delete()` require at least one `.where(...)`. All write methods and `.count()` refuse `.select(...)`, `.group_by(...)`, `.aggregate(...)`, `.having(...)`, `.order_by(...)`, `.limit(...)`, and `.offset(...)`, and all write methods refuse `.join(...)`, `.left_join(...)`, and `.full_join(...)`.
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

[MIT](LICENSE), for every tag here, the older ones too.
