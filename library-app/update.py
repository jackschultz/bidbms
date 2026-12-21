from datetime import date
from decimal import Decimal

from bidbms import BIDBMS, IntegrityError

db = BIDBMS("../data")
books = db.table("books")
friends = db.table("friends")
loans = db.table("loans")

returned_kafka = loans.where("id", "=", 4).update(returned_at=date(2026, 12, 5))
rated_kafka = books.where("id", "=", 6).update(rating=Decimal("4.75"))
new_loan = loans.insert(
    book_id=1, friend_id=3, lent_at=date(2026, 12, 5)
)
donated = books.where("id", "=", 12).delete()

print(
    f"Returned Kafka on the Shore (loan #4): {returned_kafka} loan, "
    f"updated rating -> 4.75 ({rated_kafka} book)"
)
print(
    f"Lent Lonesome Dove (book_id=1) to friend_id=3: loan #{new_loan['id']}"
)
print(f"Donated The Unconsoled (deleted id=12, no loans): {donated} book")

try:
    loans.insert(book_id=99, friend_id=3, lent_at=date(2026, 12, 6))
except IntegrityError as exc:
    print(f"Refused bad book_id: {exc}")

try:
    friends.where("id", "=", 1).delete()
except IntegrityError as exc:
    print(f"Refused deleting referenced friend: {exc}")
