from bidbms import BIDBMS, any_of, col, fn

db = BIDBMS("../data")
authors = db.table("authors")
books = db.table("books")
copies = db.table("copies")
friends = db.table("friends")
loans = db.table("loans")
reads = db.table("reads")
reviews = db.table("reviews")

# 1. Finished reads per author (at least 2 finished reads): WHERE + GROUP BY + HAVING
finished_reads_by_author = (
    authors.join("books", on=("authors.id", "books.author_id"))
    .join("reads", on=("books.id", "reads.book_id"))
    .where("reads.status", "=", "finished")
    .group_by("authors.id", "authors.name")
    .aggregate(
        finished_reads=fn.count("reads.id"),
        total_pages=fn.sum("reads.pages_read"),
        avg_pages=fn.avg("reads.pages_read"),
    )
    .having("finished_reads", ">=", 2)
    .order_by("finished_reads", "desc")
    .order_by("total_pages", "desc")
    .select("authors.name", "finished_reads", "total_pages", "avg_pages")
)
print("Finished reads per author (at least 2 finished reads):")
for row in finished_reads_by_author.all():
    print(
        f"  - {row['authors.name']}: {row['finished_reads']} reads, "
        f"{row['total_pages']} pages (avg {row['avg_pages']:.1f})"
    )

# 2. Authors with at least 2 distinct books on the shelf (copies vs distinct books)
shelf_by_author = (
    authors.join("books", on=("authors.id", "books.author_id"))
    .join("copies", on=("books.id", "copies.book_id"))
    .group_by("authors.id", "authors.name")
    .aggregate(
        distinct_books=fn.count_distinct("books.id"),
        total_copies=fn.count("copies.id"),
    )
    .having("distinct_books", ">=", 2)
    .order_by("distinct_books", "desc")
    .order_by("authors.name")
    .select("authors.name", "distinct_books", "total_copies")
)
print("\nAuthors with at least 2 books (copies vs. distinct books):")
for row in shelf_by_author.all():
    print(
        f"  - {row['authors.name']}: {row['distinct_books']} books, "
        f"{row['total_copies']} copies"
    )

# 3. Book length summary per multi-book author (clean book grain)
pages_by_author = (
    authors.join("books", on=("authors.id", "books.author_id"))
    .group_by("authors.id", "authors.name")
    .aggregate(
        book_count=fn.count("books.id"),
        total_pages=fn.sum("books.pages"),
        avg_pages=fn.avg("books.pages"),
    )
    .having("book_count", ">=", 2)
    .order_by("total_pages", "desc")
    .order_by("authors.name")
    .select("authors.name", "book_count", "total_pages", "avg_pages")
)
print("\nPages per multi-book author:")
for row in pages_by_author.all():
    print(
        f"  - {row['authors.name']}: {row['book_count']} books, "
        f"{row['total_pages']} pages (avg {row['avg_pages']:.1f})"
    )

# 4. Reading log by status (finished, reading, dnf)
reads_by_status = (
    reads.group_by("status")
    .aggregate(
        attempts=fn.count(),
        finishes=fn.count("finished_at"),
        total_pages=fn.sum("pages_read"),
        avg_pages=fn.avg("pages_read"),
        min_pages=fn.min("pages_read"),
        max_pages=fn.max("pages_read"),
    )
    .order_by("attempts", "desc")
    .order_by("status")
    .select(
        "status",
        "attempts",
        "finishes",
        "total_pages",
        "avg_pages",
        "min_pages",
        "max_pages",
    )
)
print("\nReading log by status:")
for row in reads_by_status.all():
    print(
        f"  - {row['status']:8s}: {row['attempts']} attempts, "
        f"{row['finishes']} finished, {row['total_pages']} pages "
        f"(avg {row['avg_pages']:.1f}, range {row['min_pages']}..{row['max_pages']})"
    )

# 5. Lending summary per friend (LEFT JOIN: COUNT(loans.id) vs COUNT(*))
loans_by_friend = (
    friends.left_join("loans", on=("friends.id", "loans.friend_id"))
    .group_by("friends.id", "friends.name")
    .aggregate(
        total_loans=fn.count("loans.id"),
        row_count=fn.count(),
        returned=fn.count("loans.returned_at"),
        last_lent=fn.max("loans.lent_at"),
    )
    .order_by("total_loans", "desc")
    .order_by("friends.name")
    .select(
        "friends.name",
        "total_loans",
        "row_count",
        "returned",
        "last_lent",
    )
)
print("\nLoans per friend (COUNT(loans.id) vs COUNT(*)):")
for row in loans_by_friend.all():
    print(
        f"  - {row['friends.name']:5s}: loans={row['total_loans']} "
        f"(COUNT(*)={row['row_count']}), returned={row['returned']}, "
        f"last_lent={row['last_lent']}"
    )

# 6. Whole-table aggregate on reviews (NULL ratings on DNF notes are skipped)
review_totals = (
    reviews.aggregate(
        total_reviews=fn.count(),
        rated=fn.count("rating"),
        avg_rating=fn.avg("rating"),
        min_rating=fn.min("rating"),
        max_rating=fn.max("rating"),
    )
    .select("*")
    .first()
)
assert review_totals is not None
print(
    f"\nReviews: {review_totals['total_reviews']} total, "
    f"{review_totals['rated']} rated, "
    f"avg={review_totals['avg_rating']:.2f} "
    f"({review_totals['min_rating']}..{review_totals['max_rating']})"
)

# 7. Attempts vs finishes per book (including re-reads, DNFs, and unread shelf books)
reads_by_book = (
    books.left_join("reads", on=("books.id", "reads.book_id"))
    .group_by("books.id", "books.title")
    .aggregate(
        attempts=fn.count("reads.id"),
        finishes=fn.count("reads.finished_at"),
        pages_read=fn.sum("reads.pages_read"),
    )
    .order_by("attempts", "desc")
    .order_by("books.title")
    .select("books.title", "attempts", "finishes", "pages_read")
)
print("\nReads per book (re-reads, DNFs, and unread):")
for row in reads_by_book.all():
    pages = row["pages_read"] or 0
    print(
        f"  - {row['books.title']}: {row['attempts']} attempts, "
        f"{row['finishes']} finished, {pages} pages read"
    )

# 8. A search box: the word can be in the title or in the author's name (OR)
word = "ell"
found = (
    books.join("authors", on=("books.author_id", "authors.id"))
    .where(
        any_of(
            ("books.title", "icontains", word),
            ("authors.name", "icontains", word),
        )
    )
    .order_by("books.title")
    .select("books.title", "authors.name")
)
print(f"\nBooks with {word!r} in the title or the author's name:")
for row in found.all():
    print(f"  - {row['books.title']}, by {row['authors.name']}")

# 9. Copies on the shelf: the ones no open loan holds (a subquery as a list)
lent_out = loans.where("returned_at", "is", None).select("copy_id")
on_the_shelf = copies.where("id", "not in", lent_out)
print(f"\nOn the shelf: {on_the_shelf.count()} of {copies.count()} copies")

# 10. Books longer than the average one (a subquery as one value)
average_length = books.aggregate(average=fn.avg("pages")).select("average")
longer = books.where("pages", ">", average_length).order_by("pages", "desc")
print("\nBooks longer than average:")
for row in longer.select("title", "pages").all():
    print(f"  - {row['title']}: {row['pages']} pages")

# 11. Books longer than their own author's average (a query joined as a table)
per_author = (
    books.group_by("author_id")
    .aggregate(average=fn.avg("pages"))
    .select("author_id", "average")
    .as_table("per_author")
)
longer_than_usual = (
    books.join(per_author, on=("books.author_id", "per_author.author_id"))
    .where("books.pages", ">", col("per_author.average"))
    .order_by("books.title")
    .select("books.title", "books.pages", "per_author.average")
)
print("\nBooks longer than their author's average:")
for row in longer_than_usual.all():
    print(
        f"  - {row['books.title']}: {row['books.pages']} pages "
        f"(average {row['per_author.average']:.1f})"
    )

# 12. Loans per friend on average, counting friends with none (an average of counts)
average_loans = (
    db.table(loans_by_friend.select("total_loans").as_table("per_friend"))
    .aggregate(average=fn.avg("total_loans"))
    .select("average")
    .first()
)
assert average_loans is not None
print(f"\nLoans per friend: {average_loans['average']:.2f} on average")

print("\nQuery plan (EXPLAIN ANALYZE):")
print(finished_reads_by_author.explain(analyze=True))
