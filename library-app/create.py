import csv

from bidbms import BIDBMS

db = BIDBMS("../data")
item_numbers = db.create_sequence("item_numbers")
db.create_table(
    "books",
    {
        "id": int,
        "title": str,
        "author": str,
        "year": int,
        "copy": int,
        "lent_at": str,
    },
    primary_key="id",
    unique=[("title", "author", "copy")],
    defaults={"id": item_numbers, "copy": 1, "lent_at": ""},
)
books = db.table("books")
with open("books.csv", newline="", encoding="utf-8") as f:
    for row in csv.DictReader(f):
        books.insert(
            title=row["title"],
            author=row["author"],
            year=int(row["year"]),
            copy=int(row["copy"]),
            lent_at=row["lent_at"],
        )
