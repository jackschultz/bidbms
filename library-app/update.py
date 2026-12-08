from bidbms import BIDBMS

db = BIDBMS("../data")

returned = (
    db.table("books")
    .where("title", "=", "Kafka on the Shore")
    .update(lent_at="")
)
lent = (
    db.table("books")
    .where("title", "=", "Lonesome Dove")
    .update(lent_at="2026-12-05")
)
donated = (
    db.table("books")
    .where("title", "=", "The Unconsoled")
    .delete()
)

print(f"Returned: {returned} book")
print(f"Lent out: {lent} book")
print(f"Donated (deleted): {donated} book")
