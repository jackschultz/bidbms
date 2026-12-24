from bidbms import BIDBMS, Column

db = BIDBMS("../data")
authors_id_seq = db.create_sequence("authors_id_seq")
books_id_seq = db.create_sequence("books_id_seq")
copies_id_seq = db.create_sequence("copies_id_seq")
friends_id_seq = db.create_sequence("friends_id_seq")
loans_id_seq = db.create_sequence("loans_id_seq")
reads_id_seq = db.create_sequence("reads_id_seq")
reviews_id_seq = db.create_sequence("reviews_id_seq")

db.create_table(
    "authors",
    {
        "id": Column("int", default=authors_id_seq),
        "name": "text",
    },
    primary_key="id",
    unique=["name"],
)
db.create_table(
    "books",
    {
        "id": Column("int", default=books_id_seq),
        "title": "text",
        "author_id": "int",
        "year": "int",
        "pages": "int",
    },
    primary_key="id",
    unique=[("title", "author_id")],
    foreign_keys={"author_id": ("authors", "id")},
)
db.create_table(
    "copies",
    {
        "id": Column("int", default=copies_id_seq),
        "book_id": "int",
        "copy_num": Column("int", default=1),
        "hardcover": "bool",
        "acquired_on": "date",
        "added_at": "instant",
    },
    primary_key="id",
    unique=[("book_id", "copy_num")],
    foreign_keys={"book_id": ("books", "id")},
)
db.create_table(
    "friends",
    {
        "id": Column("int", default=friends_id_seq),
        "name": "text",
    },
    primary_key="id",
    unique=["name"],
)
db.create_table(
    "loans",
    {
        "id": Column("int", default=loans_id_seq),
        "copy_id": "int",
        "friend_id": "int",
        "lent_at": "date",
        "returned_at": Column("date", nullable=True, default=None),
    },
    primary_key="id",
    unique=[("copy_id", "lent_at")],
    foreign_keys={
        "copy_id": ("copies", "id"),
        "friend_id": ("friends", "id"),
    },
)
db.create_table(
    "reads",
    {
        "id": Column("int", default=reads_id_seq),
        "book_id": "int",
        "started_at": "date",
        "finished_at": Column("date", nullable=True, default=None),
        "status": "text",
        "pages_read": "int",
    },
    primary_key="id",
    unique=[("book_id", "started_at")],
    foreign_keys={"book_id": ("books", "id")},
)
db.create_table(
    "reviews",
    {
        "id": Column("int", default=reviews_id_seq),
        "book_id": "int",
        "rating": Column("decimal", nullable=True, default=None),
        "notes": Column("text", nullable=True, default=None),
        "reviewed_at": "date",
    },
    primary_key="id",
    unique=[("book_id", "reviewed_at")],
    foreign_keys={"book_id": ("books", "id")},
)

for name in (
    "authors",
    "books",
    "copies",
    "friends",
    "loans",
    "reads",
    "reviews",
):
    db.table(name).copy_from_csv(f"{name}.csv")
