from datetime import date, timedelta

from bidbms import BIDBMS

LOAN_DAYS = 14

db = BIDBMS("../data")
murakami = (
    db.table("books")
    .where("author", "=", "Haruki Murakami")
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
