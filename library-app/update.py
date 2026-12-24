from datetime import date
from decimal import Decimal

from bidbms import BIDBMS, IntegrityError

db = BIDBMS("../data")
friends = db.table("friends")
loans = db.table("loans")
reads = db.table("reads")
reviews = db.table("reviews")

returned_loan = loans.where("id", "=", 9).update(returned_at=date(2026, 12, 5))
finished_morning = reads.where("id", "=", 4).update(
    finished_at=date(2026, 12, 6),
    status="finished",
    pages_read=666,
)
new_review = reviews.insert(
    book_id=4,
    rating=Decimal("4.85"),
    notes="Strong finish",
    reviewed_at=date(2026, 12, 6),
)
new_loan = loans.insert(copy_id=1, friend_id=3, lent_at=date(2026, 12, 7))

print(f"Returned loan #9: {returned_loan} loan")
print(f"Finished The Morning Star (read #4): {finished_morning} read")
print(f"Added review #{new_review['id']} (rating={new_review['rating']})")
print(f"Lent copy #1 to Mike (friend_id=3): loan #{new_loan['id']}")

try:
    loans.insert(copy_id=99, friend_id=3, lent_at=date(2026, 12, 8))
except IntegrityError as exc:
    print(f"Refused bad copy_id: {exc}")

try:
    friends.where("id", "=", 1).delete()
except IntegrityError as exc:
    print(f"Refused deleting referenced friend: {exc}")
