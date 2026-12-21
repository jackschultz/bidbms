from datetime import timedelta
from decimal import Decimal

from bidbms import BIDBMS

LOAN_DAYS = 14

db = BIDBMS("../data")
books = db.table("books")
friends = db.table("friends")
loans = db.table("loans")

murakami = (
    books.where("author", "=", "Haruki Murakami")
    .order_by("year")
    .select("id", "title", "year", "rating")
    .all()
)
for book in murakami:
    print(
        f"#{book['id']}: {book['title']} "
        f"({book['year']}, rating {book['rating']})"
    )

top_hardcovers = (
    books.where("hardcover", "=", True)
    .where("rating", ">=", Decimal("4.50"))
    .order_by("rating", "desc")
    .order_by("acquired_on", "asc")
    .select("title", "rating", "acquired_on")
    .all()
)
print("\nTop-rated hardcovers (rating >= 4.50):")
for book in top_hardcovers:
    print(
        f"  - {book['title']} ({book['rating']}, "
        f"acquired {book['acquired_on']})"
    )

open_loans = loans.where("returned_at", "is", None)
open_loans_ordered = open_loans.order_by("lent_at").select(
    "id", "book_id", "friend_id", "lent_at"
)
print(f"\nOpen loans ({open_loans.count()}):")
for loan in open_loans_ordered.all():
    due = loan["lent_at"] + timedelta(days=LOAN_DAYS)
    print(
        f"  - loan #{loan['id']}: book_id={loan['book_id']} "
        f"friend_id={loan['friend_id']} (lent {loan['lent_at']}, due {due})"
    )

print(f"\nFriends ({friends.count()}):")
for friend in friends.order_by("id").select("id", "name").all():
    print(f"  - #{friend['id']}: {friend['name']}")

print("\nQuery plan (EXPLAIN ANALYZE):")
print(open_loans_ordered.explain(analyze=True))
