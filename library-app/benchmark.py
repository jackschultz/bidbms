"""Measure the query execution pipeline and write path at 1M rows."""

from __future__ import annotations

import csv
import platform
import tempfile
import time
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

from bidbms import BIDBMS, Column, IntegrityError

ROW_COUNT = 1_000_000
BATCH_SIZE = 10_000
UPDATE_TARGET_ID = 499_993
UPDATE_TARGET_TITLE = "Lonesome Dove #499993"
DELETE_TARGET_IDS = (499_993, 500_005, 500_017)
RUNS = 3


def main() -> None:
    seed_path = Path(__file__).with_name("books.csv")
    with open(seed_path, newline="", encoding="utf-8") as f:
        seed = list(csv.DictReader(f))

    with tempfile.TemporaryDirectory() as tmp:
        db = BIDBMS(tmp)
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
        parsed_seed = [
            {
                "title": row["title"],
                "author": row["author"],
                "year": int(row["year"]),
                "hardcover": row["hardcover"] == "true",
                "rating": Decimal(row["rating"]),
                "acquired_on": date.fromisoformat(row["acquired_on"]),
                "added_at": datetime.fromisoformat(row["added_at"]),
                "lent_at": (
                    date.fromisoformat(row["lent_at"])
                    if row["lent_at"]
                    else None
                ),
            }
            for row in seed
        ]
        rows = (
            {
                "title": f"{parsed_seed[i % len(parsed_seed)]['title']} #{i + 1}",
                "author": parsed_seed[i % len(parsed_seed)]["author"],
                "year": parsed_seed[i % len(parsed_seed)]["year"],
                "copy": 1,
                "hardcover": parsed_seed[i % len(parsed_seed)]["hardcover"],
                "rating": parsed_seed[i % len(parsed_seed)]["rating"],
                "acquired_on": parsed_seed[i % len(parsed_seed)]["acquired_on"],
                "added_at": parsed_seed[i % len(parsed_seed)]["added_at"],
                "lent_at": parsed_seed[i % len(parsed_seed)]["lent_at"],
            }
            for i in range(ROW_COUNT)
        )

        t0 = time.perf_counter()
        inserted = db.table("books").insert_many(rows)
        load_s = time.perf_counter() - t0

        csv_path = Path(tmp) / "books.csv"
        size_before = csv_path.stat().st_size
        print(
            f"Python {platform.python_version()} — loaded {inserted:,} rows "
            f"in {load_s:.3f} s ({size_before:,} bytes / "
            f"{size_before / 1_000_000:.2f} MB)"
        )

        print("\n--- Query execution pipeline (1,000,000 rows) ---")
        books = db.table("books")
        base = books.where("year", ">=", 1990).where("lent_at", "is", None)

        q_limit = base.limit(2).select("title", "author", "copy")
        q_unsorted_offset = (
            base.offset(250_000).limit(2).select("title", "author", "copy")
        )
        q_sort = (
            base.order_by("year", "asc")
            .limit(2)
            .select("title", "author", "copy")
        )
        q_offset = (
            base.order_by("year", "asc")
            .offset(250_000)
            .limit(2)
            .select("title", "author", "copy")
        )

        print("\n1. Unsorted WHERE + LIMIT 2 (early stop):")
        print(q_limit.explain(analyze=True))

        print("\n2. Unsorted WHERE + OFFSET 250,000 + LIMIT 2 (walks skipped rows):")
        print(q_unsorted_offset.explain(analyze=True))

        print("\n3. Sorted WHERE + ORDER BY year ASC + LIMIT 2 (blocking):")
        print(q_sort.explain(analyze=True))

        print("\n4. Sorted deep OFFSET 250,000 + ORDER BY + LIMIT 2:")
        print(q_offset.explain(analyze=True))

        print("\n5. Aggregate COUNT(*) with WHERE (blocking, O(1) memory):")
        print(base.explain(count=True, analyze=True))
        print("\n--- Write path (1,000,000 rows) ---")

        bench_date = date(2026, 12, 1)
        bench_instant = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
        insert_times: list[float] = []
        for run in range(RUNS):
            t0 = time.perf_counter()
            row = db.table("books").insert(
                title=f"Benchmark Book #{ROW_COUNT + run + 1}",
                author="Benchmark Author",
                year=2026,
                copy=1,
                hardcover=True,
                rating=Decimal("4.50"),
                acquired_on=bench_date,
                added_at=bench_instant,
                lent_at=None,
            )
            insert_times.append(time.perf_counter() - t0)
            assert row["id"] == ROW_COUNT + run + 1
        median_insert = sorted(insert_times)[RUNS // 2]
        print(
            f"Insert 1 sequenced row (unique scan + _sequences.csv rewrite): "
            f"runs={[round(t, 3) for t in insert_times]} s, "
            f"median={median_insert:.3f} s"
        )

        seq_before_dup = item_numbers.current()
        dup_times: list[float] = []
        for _ in range(RUNS):
            t0 = time.perf_counter()
            try:
                db.table("books").insert(
                    title=UPDATE_TARGET_TITLE,
                    author="Larry McMurtry",
                    year=1985,
                    copy=1,
                    hardcover=True,
                    rating=Decimal("4.95"),
                    acquired_on=bench_date,
                    added_at=bench_instant,
                    lent_at=None,
                )
            except IntegrityError:
                dup_times.append(time.perf_counter() - t0)
            else:
                raise AssertionError("Expected duplicate unique key failure")
        seq_after_dup = item_numbers.current()
        assert seq_after_dup == seq_before_dup
        median_dup = sorted(dup_times)[RUNS // 2]
        print(
            f"Reject 1 duplicate insert (last_value stayed {seq_after_dup:,}, "
            f"0 skipped): runs={[round(t, 3) for t in dup_times]} s, "
            f"median={median_dup:.3f} s"
        )

        batch_rows = [
            {
                "title": f"Batch Book #{i + 1}",
                "author": "Batch Author",
                "year": 2026,
                "copy": 1,
                "hardcover": False,
                "rating": Decimal("4.25"),
                "acquired_on": bench_date,
                "added_at": bench_instant,
                "lent_at": None,
            }
            for i in range(BATCH_SIZE)
        ]
        t0 = time.perf_counter()
        batch_inserted = db.table("books").insert_many(batch_rows)
        batch_s = time.perf_counter() - t0
        assert batch_inserted == BATCH_SIZE
        print(
            f"insert_many {BATCH_SIZE:,} sequenced rows into 1M-row table "
            f"(1 unique scan + 1 _sequences.csv rewrite): {batch_s:.3f} s"
        )

        size_before_update = csv_path.stat().st_size
        update_times: list[float] = []
        for run in range(RUNS):
            new_date = date(2026, 12, 5) if run % 2 == 0 else None
            t0 = time.perf_counter()
            changed = (
                db.table("books")
                .where("id", "=", UPDATE_TARGET_ID)
                .update(lent_at=new_date)
            )
            update_times.append(time.perf_counter() - t0)
            assert changed == 1

        size_after_update = csv_path.stat().st_size
        median_update = sorted(update_times)[RUNS // 2]
        print(
            f"Update 1 row by id ({size_after_update - size_before_update:+d} "
            f"bytes, rewrote {size_after_update:,} bytes): "
            f"runs={[round(t, 3) for t in update_times]} s, "
            f"median={median_update:.3f} s"
        )

        delete_times: list[float] = []
        for target_id in DELETE_TARGET_IDS:
            t0 = time.perf_counter()
            deleted = db.table("books").where("id", "=", target_id).delete()
            delete_times.append(time.perf_counter() - t0)
            assert deleted == 1

        median_delete = sorted(delete_times)[len(delete_times) // 2]
        print(
            f"Delete 1 row by id: "
            f"runs={[round(t, 3) for t in delete_times]} s, "
            f"median={median_delete:.3f} s"
        )


if __name__ == "__main__":
    main()
