"""What the benchmark times, and how it knows each answer is right.

An operation has four parts. `args` makes what the call needs (a key, a row)
before the clock starts, and `run`, the engine's one call, is the only part
inside it. `check` compares the answer with what the rows say it must be, so a
fast wrong answer fails instead of winning. `undo`, for a write, puts the table
back the way it was, so every run starts from the same rows.

Run k of an operation works on the same row for every engine
(Answers.target), and on a different row each run.
"""

from collections.abc import Callable
from dataclasses import dataclass

from .dataset import MANY_AUTHOR, NO_AUTHOR, Answers, as_tuple, fingerprint, key, row
from .engines import Duplicate, Engine


class Wrong(Exception):
    """An engine gave a wrong answer, so its numbers can't be trusted."""


@dataclass(frozen=True)
class Op:
    name: str
    label: str
    args: Callable[[Answers, int], object]
    run: Callable[[Engine, object], object]
    check: Callable[[Engine, Answers, int, object], None]
    undo: Callable[[Engine, Answers, int], None] | None = None


def _expect(what: str, got: object, want: object) -> None:
    if got != want:
        raise Wrong(f"{what}: got {got!r}, expected {want!r}")


def _target_key(a: Answers, k: int) -> object:
    return key(row(a.target(k)))


def _check_all(e: Engine, a: Answers, k: int, found: object) -> None:
    _expect(
        "(rows, checksum) of the whole table", fingerprint(e.tuples(found)), a.every_row
    )


def _check_find(e: Engine, a: Answers, k: int, found: object) -> None:
    _expect("rows found by primary key", e.tuples(found), [as_tuple(row(a.target(k)))])


def _check_many(e: Engine, a: Answers, k: int, found: object) -> None:
    _expect(
        f"(rows, checksum) by {MANY_AUTHOR}",
        fingerprint(e.tuples(found)),
        a.many_author,
    )


def _check_none(e: Engine, a: Answers, k: int, found: object) -> None:
    _expect(f"rows by {NO_AUTHOR}", e.tuples(found), [])


def _new_row(a: Answers, k: int) -> dict[str, str | int]:
    # No title in the dataset ends in " (new)", so this key is never taken
    return {
        "title": f"Bench insert {k} (new)",
        "author": "Bench",
        "year": 2026,
        "copy": 1,
        "lent_at": "",
    }


def _check_inserted(e: Engine, a: Answers, k: int, result: object) -> None:
    new = _new_row(a, k)
    _expect(
        "the row read back after the insert",
        e.tuples(e.find(key(new))),
        [as_tuple(new)],
    )


def _undo_insert(e: Engine, a: Answers, k: int) -> None:
    _expect("rows deleted to undo the insert", e.delete(key(_new_row(a, k))), 1)


def _insert_duplicate(e: Engine, taken: object) -> object:
    try:
        e.insert(taken)
    except Duplicate:
        return "refused"
    return "accepted"


def _check_refused(e: Engine, a: Answers, k: int, result: object) -> None:
    _expect("an insert of a primary key already in the table", result, "refused")


LENT = "2026-12-14"


def _check_one(e: Engine, a: Answers, k: int, count: object) -> None:
    _expect("rows changed", count, 1)


def _check_updated(e: Engine, a: Answers, k: int, count: object) -> None:
    _check_one(e, a, k, count)
    after = {**row(a.target(k)), "lent_at": LENT}
    _expect(
        "the row read back after the update",
        e.tuples(e.find(key(after))),
        [as_tuple(after)],
    )


def _undo_update(e: Engine, a: Answers, k: int) -> None:
    before = row(a.target(k))
    _expect("rows put back", e.update(key(before), "lent_at", before["lent_at"]), 1)


def _undo_delete(e: Engine, a: Answers, k: int) -> None:
    e.insert(row(a.target(k)))


# Reads first, then writes, each write undone after its run
OPS: tuple[Op, ...] = (
    Op(
        "read_all",
        "Read every row",
        lambda a, k: None,
        lambda e, _: e.read_all(),
        _check_all,
    ),
    Op(
        "find_by_key",
        "Find one row by its primary key",
        _target_key,
        lambda e, found: e.find(found),
        _check_find,
    ),
    Op(
        "filter_many",
        f"Filter on a non-key column, a quarter match ({MANY_AUTHOR})",
        lambda a, k: MANY_AUTHOR,
        lambda e, author: e.filter_eq("author", author),
        _check_many,
    ),
    Op(
        "filter_none",
        "Filter on a non-key column, nothing matches",
        lambda a, k: NO_AUTHOR,
        lambda e, author: e.filter_eq("author", author),
        _check_none,
    ),
    Op(
        "insert_one",
        "Insert one row (its key checked for uniqueness)",
        _new_row,
        lambda e, new: e.insert(new),
        _check_inserted,
        _undo_insert,
    ),
    Op(
        "insert_duplicate",
        "Refuse one row whose primary key is taken",
        lambda a, k: row(a.target(k)),
        _insert_duplicate,
        _check_refused,
    ),
    Op(
        "update_one",
        "Update one row found by its primary key",
        _target_key,
        lambda e, found: e.update(found, "lent_at", LENT),
        _check_updated,
        _undo_update,
    ),
    Op(
        "delete_one",
        "Delete one row found by its primary key",
        _target_key,
        lambda e, found: e.delete(found),
        _check_one,
        _undo_delete,
    ),
)
