# Conformance

`python3 -m conformance` runs the same cases on bidbms, SQLite and PostgreSQL
and reports where bidbms answers differently. PostgreSQL is the reference.

A case is data in a file, written against the API and not against bidbms's
code, so a case can exist before bidbms can run it. The suite writes its own
SQL for PostgreSQL and SQLite from the case. When bidbms lacks a feature a
case needs, the case is "not built" for bidbms, and it turns to "same" on the
day the feature lands.

## Running it

From the repository's root:

```sh
python3 -m conformance                 # no server needed: PostgreSQL's saved answers
python3 -m conformance --random 5000   # more random cases than the 200 it runs
python3 -m conformance --seed 123      # only the random case seed 123 makes
python3 -m conformance --bidbms ../other-checkout   # another checkout of bidbms
```

It prints a table for each engine and exits 1 when any case failed.

With a PostgreSQL server running, every case runs on it live, random cases
too. It needs PostgreSQL 17 or later and `psycopg`. Start the throwaway
server [bench/README.md](../bench/README.md) describes, then:

```sh
uv run --with 'psycopg[binary]' python -m conformance
uv run --with 'psycopg[binary]' python -m conformance --record   # save its answers again
uv run --with 'psycopg[binary]' python -m conformance --live     # fail when no server answers
```

`BIDBMS_POSTGRES_DSN` or `--postgres-dsn` points it at another server.
`tests/test_conformance.py` runs the suite the way CI can, with no server.

## What a result is

| Result | Meaning |
|---|---|
| Same | Every step answered as the reference did |
| Listed | It differed only in ways [DIFFERENCES.md](DIFFERENCES.md) lists, each with its reason |
| Not built | The engine lacks a feature the case needs |
| No reference | The reference cannot run the case |
| Fail | Anything else |

## What "the same answer" means

Two engines can both be right and answer with different lists, because SQL
leaves the order of tied rows open. The rules are in `same.py`:

- A read whose order leaves no ties is one list, and must match row for row.
- Any other read is a bag: the same rows, as many times each, in any order.
  The columns it sorted by must still run in the same order.
- A read with a limit or an offset must order by the primary key last, or the
  case is refused when it loads, since ties could change which rows it holds.
- A value is the same when its type and its value are. `True` is not `1`, and
  the decimal `1.10` is the decimal `1.1`.
- A refusal is compared too: a taken key must be refused by both, as a taken
  key. A write that would break a foreign key must be refused as a broken
  foreign key (`foreign_key`), and bidbms says so with an `IntegrityError`
  whose text holds "foreign key".
- After every write, the whole table is read from each engine and compared.

The SQL the suite writes leaves nothing to a system's defaults. In PostgreSQL
text takes the `pg_c_utf8` collation, which sorts by character code as bidbms
does and follows Unicode for upper and lower case. NULLs are placed, the time
zone is UTC, and `LIKE` has no escape character. A foreign key is written
with `ON DELETE RESTRICT ON UPDATE RESTRICT`, so a delete or a key change is
refused while a row still points at it, and SQLite is told to check foreign
keys, which it does not do on its own.

## Where the cases come from

- **Fixed cases** are in `cases/`, one file for each area. Each shows one
  thing, with real rows. PostgreSQL's answers to them are saved in
  `expected/postgresql.json`, so a run needs no server and a new PostgreSQL
  version shows up as a diff of that file.
- **Random cases** are made from a seed (`generate.py`): a table of one to
  four columns of any type, with keys, and up to 30 writes and reads. They
  use only the features every engine in the run has. A failing case is cut
  down to the fewest steps that still fail and printed with its seed.

bidbms also prints SQL for a query (`Query.sql()`). The suite runs that SQL
on SQLite and PostgreSQL and expects the rows bidbms itself answered with.

A table in a case can hold foreign keys, and tables are listed parents first:

```json
{"name": "loans", "primary_key": ["id"],
 "columns": [{"name": "id", "type": "int"}, {"name": "book_id", "type": "int"}],
 "foreign_keys": {"book_id": ["books", "id"]}}
```

A read can join tables, and a join is an inner join unless it says `left`:

```json
{"read": {"table": "friends",
          "joins": [{"table": "loans", "on": ["friends.id", "loans.friend_id"], "kind": "left"}],
          "where": [["loans.id", "is", null]]}}
```

The filters in a `where` or a `having` must all match, and a group in place of
a filter needs any one, or every one, of its own:

```json
{"read": {"table": "loans",
          "where": [["returned_at", "is", null],
                    {"any_of": [["friend_id", "=", 2],
                                {"all_of": [["id", ">", 3], ["id", "<", 6]]}]}]}}
```

The value in a filter can be another read, a subquery, which selects one column.
It is a list for `in` and `not in`, and one value for any other operator:

```json
{"read": {"table": "books",
          "where": [["pages", ">", {"query": {"table": "books", "select": ["average"],
                                              "aggregate": {"average": ["avg", "pages"]}}}]]}}
```

A filter can also compare with another column of the row, as in
`["pages_read", "<", {"col": "pages"}]`.

`with` names a read that this one then uses as a table. A column that read
selects as `authors.id` is `id` in it:

```json
{"read": {"table": "per_friend",
          "with": {"per_friend": {"table": "loans", "group_by": ["friend_id"], "select": ["loans"],
                                  "aggregate": {"loans": ["count", "*"]}}},
          "aggregate": {"average": ["avg", "loans"]}}}
```

A read can group its rows. `aggregate` names each aggregate with a
`[function, column]` pair, and `having` filters the groups by a group key
column or an aggregate's name:

```json
{"read": {"table": "books", "group_by": ["author_id"],
          "aggregate": {"book_count": ["count", "*"], "total_pages": ["sum", "pages"]},
          "having": [["book_count", ">=", 2]]}}
```

A case needs every type its answers and its `having` hold, not only its tables' types: `sum`
of an `int` column answers a `decimal`, so SQLite, which has no decimal type,
leaves that case out.

A case can be ahead of bidbms. It runs on SQLite and PostgreSQL, and bidbms
answers "not built" until it has the feature the case needs.

## How it's put together

| File | Holds |
|---|---|
| `shapes.py` | A table, a step, a case and an outcome, and how each is written as JSON |
| `same.py` | The rules above |
| `engines/` | One file for each system. `bidbms_csv.py` is the only file that imports bidbms |
| `differences.py` | Every allowed difference, and exactly which answers each covers |
| `run.py` | Runs cases on engines and judges them |
| `generate.py` | Random cases, and cutting a failing one down |
| `report.py` | The tables it prints |

To add:

- **A case:** an entry in a file under `cases/`, then `--record` with
  PostgreSQL running.
- **A feature bidbms gains:** nothing here. `bidbms_csv.py` reads what bidbms
  has from the package, so the waiting cases start to run.
- **A kind of step:** a class in `shapes.py` and a `do_<kind>` method in each
  engine that has it. An engine without the method answers "not built".
- **An engine:** a class with `features`, `start`, `load` and its `do_<kind>`
  methods. An SQL engine starts from `SqlEngine`.
- **A difference:** an entry in `differences.py`, a case that names it in
  `shows`, and `DIFFERENCES.md` written again from `differences.render()`.

## Not here yet

MySQL, real data sets, and timing, which [bench/](../bench/README.md) does.
Random cases have one table, so they make no foreign keys and no joins.
