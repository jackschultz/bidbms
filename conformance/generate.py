"""Random cases: a seeded table and a run of writes and reads on it.

Each column draws from a few hard values, so keys collide and filters match."""

from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal

from .shapes import (
    Aggregate,
    Case,
    Col,
    Column,
    Count,
    Delete,
    Filter,
    Group,
    Insert,
    InsertMany,
    Order,
    Read,
    Step,
    Table,
    Update,
    Value,
)

POOLS: dict[str, tuple[Value, ...]] = {
    "int": (0, 1, -1, 2, 7, 42, 2**31, -(2**31) - 1, 2**63 - 1, -(2**63)),
    "text": (
        "",
        "a",
        "b",
        "A",
        "a,b",
        'say "hi"',
        "two\nlines",
        "cr\rhere",
        "crlf\r\n",
        " a",
        "a ",
        "\u00e9",  # é as one character
        "e\u0301",  # é as e and a combining accent
        "\U0001f642",
        "NULL",
        "0",
        "\t",
    ),
    "bool": (True, False),
    "float": (0.0, 1.5, -2.25, 0.1, 1e300, 5e-324, 3.0),
    "decimal": (
        Decimal("0"),
        Decimal("1.10"),
        Decimal("1.1"),
        Decimal("-5.5"),
        Decimal("7"),
        Decimal("12345678901234567890.123456789"),
    ),
    "date": (
        date(1970, 1, 1),
        date(2000, 2, 29),
        date(2026, 3, 1),
        date(1, 1, 1),
        date(9999, 12, 31),
    ),
    "instant": (
        datetime(2026, 3, 1, 12, tzinfo=UTC),
        datetime(1970, 1, 1, 0, 0, 0, 1, tzinfo=UTC),
        datetime(2038, 1, 19, 3, 14, 8, tzinfo=UTC),
        datetime(2000, 2, 29, 23, 59, 59, 999999, tzinfo=UTC),
    ),
}
MOST_STEPS = 30
KINDS = (
    ("insert",) * 6
    + ("insert_many",) * 2
    + ("update",) * 3
    + ("delete",) * 3
    + ("read",) * 6
    + ("count",)
)
COMPARISONS = ("!=", "<", "<=", ">", ">=")


def random_case(seed: int, features: frozenset[str]) -> Case:  # noqa: C901
    """The case a seed makes, using only these features."""
    rng = random.Random(seed)
    types = [t for t in POOLS if f"type.{t}" in features]
    names = [f"c{i}" for i in range(rng.randint(1, 4))]
    kinds = {c: rng.choice(types) for c in names}
    primary_key = tuple(rng.sample(names, rng.randint(1, len(names))))
    unique = tuple(
        tuple(rng.sample(names, rng.randint(1, len(names))))
        for _ in range(rng.randint(0, 2))
    )
    nulls = "null" in features
    nullable = {c: nulls and c not in primary_key and rng.random() < 0.5 for c in names}
    pools: dict[str, tuple[Value, ...]] = {}
    for c in names:
        pool = POOLS[kinds[c]]
        drawn = tuple(rng.sample(pool, rng.randint(1, min(4, len(pool)))))
        pools[c] = drawn + (None,) if nullable[c] else drawn
    columns = tuple(Column(c, kinds[c], nullable[c]) for c in names)
    table = Table("t", columns, primary_key, unique)

    def a_row() -> dict[str, Value]:
        return {c: rng.choice(pools[c]) for c in names}

    def some_values() -> dict[str, Value]:
        return {
            c: rng.choice(pools[c])
            for c in rng.sample(names, rng.randint(1, len(names)))
        }

    def a_subquery(column: str) -> Filter:
        """A list from a column of the same type, or its largest or smallest value."""
        other = rng.choice([c for c in names if kinds[c] == kinds[column]])
        where = (a_filter(rng.choice(names)),) if rng.random() < 0.6 else ()
        if kinds[column] != "bool" and rng.random() < 0.5:
            op = rng.choice(("=", *COMPARISONS))
            most = Aggregate("m", rng.choice(("min", "max")), other)
            return (column, op, Read("t", ("m",), where, aggregates=(most,)))
        op = "in" if nullable[other] else rng.choice(("in", "not in"))
        return (column, op, Read("t", (other,), where))

    def a_filter(column: str) -> Filter:
        if "where.subquery" in features and rng.random() < 0.1:
            return a_subquery(column)
        if "where.col" in features and rng.random() < 0.1:
            other = rng.choice([c for c in names if kinds[c] == kinds[column]])
            ops = ("=", *COMPARISONS, "is distinct from", "is not distinct from")
            return (column, rng.choice(ops), Col(other))
        value = rng.choice(pools[column])
        roll = rng.random()
        if roll < 0.15 and "where.in" in features:
            listed = list(rng.sample(pools[column], rng.randint(0, len(pools[column]))))
            return (
                column,
                rng.choice(("in", "not in")),
                tuple(v for v in listed if v is not None),
            )
        if roll < 0.25 and "where.distinct" in features:
            return (
                column,
                rng.choice(("is distinct from", "is not distinct from")),
                value,
            )
        if value is None:
            return (column, rng.choice(("is", "is not")), None)
        if roll < 0.55 and "where" in features:
            return (column, rng.choice(COMPARISONS), value)
        return (column, "=", value)

    def a_group(deepest: int) -> Group:
        members = tuple(
            a_group(deepest - 1)
            if deepest and rng.random() < 0.3
            else a_filter(rng.choice(names))
            for _ in range(rng.randint(1, 3))
        )
        return Group(rng.choice(("any_of", "any_of", "all_of")), members)

    def filters() -> tuple[Filter, ...]:
        plain = tuple(
            a_filter(c) for c in rng.sample(names, rng.randint(1, len(names)))
        )
        if "where.any_of" in features and rng.random() < 0.4:
            return (*plain[1:], a_group(2))
        return plain

    def a_read() -> Read:
        select = (
            ("*",)
            if rng.random() < 0.4
            else tuple(rng.sample(names, rng.randint(1, len(names))))
        )
        where = filters() if rng.random() < 0.8 else ()
        order: list[Order] = []
        if rng.random() < 0.5 and "order_by" in features:
            for c in rng.sample(names, rng.randint(1, len(names))):
                first = "order_by.nulls" in features and rng.random() < 0.3
                order.append(
                    (c, rng.choice(("asc", "desc")), "first" if first else "last")
                )
        limit = offset = None
        if rng.random() < 0.3 and {"limit", "order_by"} <= features:
            ordered = {c for c, _, _ in order}
            order += [(c, "asc", "last") for c in primary_key if c not in ordered]
            limit = rng.choice((None, 0, 1, 2, 5))
            offset = (
                rng.choice((None, 0, 1, 3))
                if limit is not None
                else rng.choice((0, 1, 3))
            )
        if "read.from_query" in features and rng.random() < 0.2:
            within = Read("t", tuple(rng.sample(names, len(names))), filters())
            named = (("d", within),)
            return Read("d", select, where, tuple(order), limit, offset, named=named)
        return Read("t", select, where, tuple(order), limit, offset)

    steps: list[Step] = []
    for _ in range(rng.randint(1, MOST_STEPS)):
        kind = rng.choice(KINDS)
        if kind == "insert":
            steps.append(Insert("t", a_row()))
        elif kind == "insert_many":
            steps.append(
                InsertMany("t", tuple(a_row() for _ in range(rng.randint(0, 4))))
            )
        elif kind == "update":
            steps.append(
                Update("t", some_values(), filters() if rng.random() < 0.8 else ())
            )
        elif kind == "delete":
            steps.append(Delete("t", filters() if rng.random() < 0.85 else ()))
        elif kind == "count":
            steps.append(Count("t", filters() if rng.random() < 0.7 else ()))
        else:
            steps.append(a_read())
    return Case(f"random_{seed}", (table,), {}, tuple(steps), area="random")


def cut_down(case: Case, fails: Callable[[Case], bool]) -> Case:
    """The fewest of a failing case's steps that still fail, dropped one at a time."""
    steps = list(case.steps)
    for i in reversed(range(len(steps))):
        fewer = steps[:i] + steps[i + 1 :]
        if fewer and fails(replace(case, steps=tuple(fewer))):
            steps = fewer
    return replace(case, steps=tuple(steps))
