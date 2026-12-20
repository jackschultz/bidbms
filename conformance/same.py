"""What "the same answer" means, as written rules.

Two engines can both be right and answer with different lists: SQL leaves the
order of tied rows open. So a read is compared in one of two ways. Where its
order leaves no ties, the two answers are one list and must match row for row.
Otherwise they are bags: the same rows, as many times each, in any order, and
the columns the read sorted by must still run in the same order in both.

A value is the same when its type and its value are: True is not 1, and the
decimal 1.10 is the decimal 1.1.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence

from .shapes import Outcome, Read, Rows, Step, Tables, Value


def _key(value: Value) -> tuple[type, Value]:
    return (type(value), value)


def _row_key(row: Sequence[Value]) -> tuple:
    return tuple(_key(v) for v in row)


def how_to_compare(step: Step, tables: Tables) -> tuple[str, tuple[int, ...]]:
    """Whether a step's rows are a list or a bag, and where its sort columns sit."""
    if not isinstance(step, Read):
        return "bag", ()
    if step.order_by and step.unique_order(tables):
        return "list", ()
    columns = step.columns(tables)
    wanted = [c for c, _, _ in step.order_by]
    if not all(c in columns for c in wanted):
        return "bag", ()
    return "bag", tuple(columns.index(c) for c in wanted)


def same(
    got: Outcome, want: Outcome, how: str = "bag", sorted_by: Sequence[int] = ()
) -> str | None:
    """None when the two outcomes are the same; otherwise what differs."""
    if type(got) is not type(want):
        return f"answered {got!r}, and the reference {want!r}"
    if not isinstance(got, Rows) or not isinstance(want, Rows):
        return None if got == want else f"answered {got!r}, and the reference {want!r}"
    if got.columns != want.columns:
        return f"columns {got.columns!r}, and the reference's {want.columns!r}"
    mine = [_row_key(r) for r in got.rows]
    theirs = [_row_key(r) for r in want.rows]
    if how == "list":
        if mine == theirs:
            return None
        return _first_difference(got, want)
    if Counter(mine) != Counter(theirs):
        return _bag_difference(got, want)
    for mine_row, their_row in zip(mine, theirs):
        if [mine_row[i] for i in sorted_by] != [their_row[i] for i in sorted_by]:
            return (
                "the same rows, but sorted differently: "
                f"{_short(got.rows)}, and the reference {_short(want.rows)}"
            )
    return None


def _short(rows: Sequence[Sequence[Value]], most: int = 6) -> str:
    shown = ", ".join(repr(tuple(r)) for r in rows[:most])
    more = f", and {len(rows) - most} more" if len(rows) > most else ""
    return f"[{shown}{more}]"


def _first_difference(got: Rows, want: Rows) -> str:
    if len(got.rows) != len(want.rows):
        return (
            f"{len(got.rows)} rows, and the reference {len(want.rows)}: "
            f"{_short(got.rows)}, and the reference {_short(want.rows)}"
        )
    for n, (mine, theirs) in enumerate(zip(got.rows, want.rows), start=1):
        if _row_key(mine) != _row_key(theirs):
            return f"row {n} is {mine!r}, and the reference's is {theirs!r}"
    return "the rows differ"


def _bag_difference(got: Rows, want: Rows) -> str:
    mine = Counter(_row_key(r) for r in got.rows)
    theirs = Counter(_row_key(r) for r in want.rows)
    extra = [tuple(v for _, v in key) for key in (mine - theirs)]
    missing = [tuple(v for _, v in key) for key in (theirs - mine)]
    parts = []
    if extra:
        parts.append(f"rows the reference does not have: {_short(extra)}")
    if missing:
        parts.append(f"rows only the reference has: {_short(missing)}")
    return "; ".join(parts)
