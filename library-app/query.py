from datetime import date, timedelta

from bidbms import BIDBMS

LOAN_DAYS = 14

db = BIDBMS("../data")
books = db.table("books")

murakami = (
    books.where("author", "=", "Haruki Murakami")
    .order_by("year")
    .select("title", "year", "lent_at")
    .all()
)
for book in murakami:
    if not book["lent_at"]:
        print(f"At home: {book['title']} ({book['year']})")
    else:
        due = date.fromisoformat(book["lent_at"]) + timedelta(
            days=LOAN_DAYS
        )
        print(f"Lent out: {book['title']} (due {due})")

recent_available = (
    books.where("year", ">=", 1990).where("lent_at", "=", "")
)
total_recent = recent_available.count()
oldest_two = (
    recent_available.order_by("year")
    .limit(2)
    .select("title", "author", "copy")
)
print(f"\nOldest 2 of {total_recent} available books (1990+):")
for book in oldest_two.all():
    print(f"  - {book['title']} — {book['author']} (copy {book['copy']})")

next_due = (
    books.where("lent_at", "!=", "")
    .order_by("lent_at")
    .select("title", "lent_at")
    .first()
)
if next_due is not None:
    due = date.fromisoformat(next_due["lent_at"]) + timedelta(days=LOAN_DAYS)
    print(f"\nNext book due: {next_due['title']} (due {due})")

print("\nQuery plan (EXPLAIN ANALYZE):")
print(oldest_two.explain(analyze=True))
