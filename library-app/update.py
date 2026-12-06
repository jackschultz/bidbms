from bidbms import BIDBMS

db = BIDBMS("../data")

returned = db.update(
    "books",
    where={"title": "Kafka on the Shore"},
    values={"lent_at": ""},
)
lent = db.update(
    "books",
    where={"title": "Lonesome Dove"},
    values={"lent_at": "2026-12-05"},
)
donated = db.delete("books", title="The Unconsoled")

print(f"Returned: {returned} book")
print(f"Lent out: {lent} book")
print(f"Donated (deleted): {donated} book")
