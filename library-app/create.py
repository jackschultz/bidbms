import csv
from datetime import date, datetime
from decimal import Decimal

from bidbms import BIDBMS

db = BIDBMS("../data")
item_numbers = db.create_sequence("item_numbers")
db.create_table(
    "books",
    {
        "id": "int",
        "title": "text",
        "author": "text",
        "year": "int",
        "copy": "int",
        "hardcover": "bool",
        "rating": "decimal",
        "acquired_on": "date",
        "added_at": "instant",
        "lent_at": "text",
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
            hardcover=row["hardcover"] == "true",
            rating=Decimal(row["rating"]),
            acquired_on=date.fromisoformat(row["acquired_on"]),
            added_at=datetime.fromisoformat(row["added_at"]),
            lent_at=row["lent_at"],
        )
