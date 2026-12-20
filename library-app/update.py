from datetime import date
from decimal import Decimal

from bidbms import BIDBMS

db = BIDBMS("../data")
books = db.table("books")

returned_kafka = books.where("id", "=", 6).update(
    lent_at=None, rating=Decimal("4.75")
)
lent_dove = books.where("title", "=", "Lonesome Dove").update(
    lent_at=date(2026, 12, 5)
)
returned_dove_2 = books.where("id", "=", 2).update(lent_at=None)
donated = books.where("id", "=", 12).delete()

print(
    f"Returned Kafka on the Shore (id=6, rating -> 4.75): "
    f"{returned_kafka} copy"
)
print(f"Lent out Lonesome Dove: {lent_dove} copies")
print(f"Returned Lonesome Dove (id=2): {returned_dove_2} copy")
print(f"Donated (deleted id=12): {donated} copy")
