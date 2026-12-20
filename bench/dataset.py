"""The rows every engine loads, and the answers every operation has to give.

Row i is a pure function of i, so each engine is loaded with exactly the same
rows, and every answer is worked out here from the rows themselves, never by
asking an engine.
"""

import zlib
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Self

TABLE = "books"
COLUMNS: dict[str, type] = {
    "title": str,
    "author": str,
    "year": int,
    "copy": int,
    "lent_at": str,
}
PRIMARY_KEY = ("title", "author", "copy")

# The library app's books (library-app/books.csv); row i is book i % 12 with
# " #<i + 1>" on its title, so every title is different.
BOOKS = (
    ("Lonesome Dove", "Larry McMurtry", 1985),
    ("Lonesome Dove", "Larry McMurtry", 1985),
    ("My Struggle: Book 1", "Karl Ove Knausgård", 2009),
    ("Morning Star", "Karl Ove Knausgård", 2020),
    ("The Wind-Up Bird Chronicle", "Haruki Murakami", 1994),
    ("Kafka on the Shore", "Haruki Murakami", 2002),
    ("Killing Commendatore", "Haruki Murakami", 2017),
    ("Seeing That Frees", "Rob Burbea", 2014),
    ("Catch-22", "Joseph Heller", 1961),
    ("One Hundred Years of Solitude", "Gabriel García Márquez", 1967),
    ("The Remains of the Day", "Kazuo Ishiguro", 1989),
    ("The Unconsoled", "Kazuo Ishiguro", 1995),
)
# A quarter of the rows (3 of the 12 books), and none
MANY_AUTHOR = "Haruki Murakami"
NO_AUTHOR = "Nobody"

Row = dict[str, str | int]


def row(i: int) -> Row:
    title, author, year = BOOKS[i % len(BOOKS)]
    return {
        "title": f"{title} #{i + 1}",
        "author": author,
        "year": year,
        "copy": 1 + i % 2,
        "lent_at": "2026-11-24" if i % 3 == 0 else "",
    }


def rows(size: int) -> list[Row]:
    return [row(i) for i in range(size)]


def as_tuple(values: Row) -> tuple[str | int, ...]:
    return tuple(values[col] for col in COLUMNS)


def key(values: Row) -> tuple[str | int, ...]:
    return tuple(values[col] for col in PRIMARY_KEY)


def fingerprint(found: Iterable[tuple[str | int, ...]]) -> tuple[int, int]:
    """How many rows, and a sum of their checksums that doesn't depend on order.

    Two results with the same rows, in any order, have the same fingerprint;
    a missing, extra, duplicated or changed row changes it.
    """
    count = total = 0
    for values in found:
        count += 1
        total = (total + zlib.crc32(repr(values).encode())) & 0xFFFFFFFFFFFFFFFF
    return count, total


@dataclass(frozen=True)
class Answers:
    """What a table of `size` rows holds, worked out from the rows alone."""

    size: int
    every_row: tuple[int, int]
    many_author: tuple[int, int]

    @classmethod
    def of(cls, size: int) -> Self:
        every = [as_tuple(row(i)) for i in range(size)]
        return cls(
            size=size,
            every_row=fingerprint(every),
            many_author=fingerprint(r for r in every if r[1] == MANY_AUTHOR),
        )

    def target(self, k: int) -> int:
        """The row that run k of an operation works on: a different one each run,
        spread over the whole table, and the same one for every engine."""
        return (self.size // 2 + k * 7919) % self.size
