from bidbms import BIDBMS, Column

db = BIDBMS("../data")
item_numbers = db.create_sequence("item_numbers")
friend_numbers = db.create_sequence("friend_numbers")
loan_numbers = db.create_sequence("loan_numbers")

db.create_table(
    "books",
    {
        "id": Column("int", default=item_numbers),
        "title": "text",
        "author": "text",
        "year": "int",
        "copy": Column("int", default=1),
        "hardcover": "bool",
        "rating": "decimal",
        "acquired_on": "date",
        "added_at": "instant",
    },
    primary_key="id",
    unique=[("title", "author", "copy")],
)
db.create_table(
    "friends",
    {
        "id": Column("int", default=friend_numbers),
        "name": "text",
    },
    primary_key="id",
    unique=["name"],
)
db.create_table(
    "loans",
    {
        "id": Column("int", default=loan_numbers),
        "book_id": "int",
        "friend_id": "int",
        "lent_at": "date",
        "returned_at": Column("date", nullable=True, default=None),
    },
    primary_key="id",
    unique=[("book_id", "lent_at")],
    foreign_keys={
        "book_id": ("books", "id"),
        "friend_id": ("friends", "id"),
    },
)

db.table("books").copy_from_csv("books.csv")
db.table("friends").copy_from_csv("friends.csv")
db.table("loans").copy_from_csv("loans.csv")
