from bidbms import BIDBMS, Column

db = BIDBMS("../data")
item_numbers = db.create_sequence("item_numbers")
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
        "lent_at": Column("date", nullable=True, default=None),
    },
    primary_key="id",
    unique=[("title", "author", "copy")],
)
db.table("books").copy_from_csv("books.csv")
