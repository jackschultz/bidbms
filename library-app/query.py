from datetime import timedelta

from bidbms import BIDBMS

LOAN_DAYS = 14

db = BIDBMS("../data")
books = db.table("books")
friends = db.table("friends")
loans = db.table("loans")

open_loans_base = (
    loans.join("books", on=("loans.book_id", "books.id"))
    .join("friends", on=("loans.friend_id", "friends.id"))
    .where("loans.returned_at", "is", None)
)
open_loans = open_loans_base.order_by("loans.lent_at").select(
    "books.title", "friends.name", "loans.lent_at"
)
print(f"Open loans ({open_loans_base.count()}):")
for row in open_loans.all():
    due = row["loans.lent_at"] + timedelta(days=LOAN_DAYS)
    print(
        f"  - {row['books.title']} -> {row['friends.name']} "
        f"(lent {row['loans.lent_at']}, due {due})"
    )

all_friends = (
    friends.left_join("loans", on=("friends.id", "loans.friend_id"))
    .left_join("books", on=("loans.book_id", "books.id"))
    .order_by("friends.id")
    .order_by("loans.id")
    .select("friends.name", "books.title", "loans.lent_at", "loans.returned_at")
)
print("\nEvery friend and their loans (LEFT JOIN):")
for row in all_friends.all():
    title = row["books.title"] or "(no loans)"
    print(f"  - {row['friends.name']}: {title}")

no_loans = (
    friends.left_join("loans", on=("friends.id", "loans.friend_id"))
    .where("loans.id", "is", None)
    .order_by("friends.id")
    .select("friends.name")
)
print("\nFriends who have never borrowed a book:")
for row in no_loans.all():
    print(f"  - {row['friends.name']}")

print("\nQuery plan (EXPLAIN ANALYZE):")
print(open_loans.explain(analyze=True))
