from bidbms import BIDBMS

db = BIDBMS("../data")
books = db.table("books")

returned_kafka = (
    books.where("title", "=", "Kafka on the Shore")
    .where("author", "=", "Haruki Murakami")
    .where("copy", "=", 1)
    .update(lent_at="")
)
lent_dove = (
    books.where("title", "=", "Lonesome Dove")
    .where("author", "=", "Larry McMurtry")
    .update(lent_at="2026-12-05")
)
returned_dove_2 = (
    books.where("title", "=", "Lonesome Dove")
    .where("author", "=", "Larry McMurtry")
    .where("copy", "=", 2)
    .update(lent_at="")
)
donated = (
    books.where("title", "=", "The Unconsoled")
    .where("author", "=", "Kazuo Ishiguro")
    .where("copy", "=", 1)
    .delete()
)

print(f"Returned Kafka on the Shore: {returned_kafka} copy")
print(f"Lent out Lonesome Dove: {lent_dove} copies")
print(f"Returned Lonesome Dove (copy 2): {returned_dove_2} copy")
print(f"Donated (deleted): {donated} copy")
