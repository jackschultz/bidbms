import csv

from bidbms import BIDBMS

db = BIDBMS("../data")
db.create_table(
    "books",
    {
        "title": str,
        "author": str,
        "year": int,
        "lent_at": str,
    },
)
with open("books.csv", newline="", encoding="utf-8") as f:
    for row in csv.DictReader(f):
        db.insert(
            "books",
            title=row["title"],
            author=row["author"],
            year=int(row["year"]),
            lent_at=row["lent_at"],
        )
