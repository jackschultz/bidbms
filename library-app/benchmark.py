"""Measure updating and deleting 1 row in a 1,000,000-row CSV table."""

from __future__ import annotations

import csv
import platform
import tempfile
import time
from pathlib import Path

from bidbms import BIDBMS

ROW_COUNT = 1_000_000
UPDATE_TARGET = "Lonesome Dove #499995"
DELETE_TARGETS = (
    "Lonesome Dove #499995",
    "Lonesome Dove #500006",
    "Lonesome Dove #500017",
)
RUNS = 3


def main() -> None:
    seed_path = Path(__file__).with_name("books.csv")
    with open(seed_path, newline="", encoding="utf-8") as f:
        seed = list(csv.DictReader(f))

    with tempfile.TemporaryDirectory() as tmp:
        db = BIDBMS(tmp)
        db.create_table(
            "books",
            {"title": str, "author": str, "year": int, "lent_at": str},
        )
        rows = (
            {
                "title": f"{seed[i % len(seed)]['title']} #{i + 1}",
                "author": seed[i % len(seed)]["author"],
                "year": int(seed[i % len(seed)]["year"]),
                "lent_at": seed[i % len(seed)]["lent_at"],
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

        update_times: list[float] = []
        for run in range(RUNS):
            new_date = "2026-12-05" if run % 2 == 0 else ""
            t0 = time.perf_counter()
            changed = (
                db.table("books")
                .where("title", "=", UPDATE_TARGET)
                .update(lent_at=new_date)
            )
            update_times.append(time.perf_counter() - t0)
            assert changed == 1

        size_after_update = csv_path.stat().st_size
        median_update = sorted(update_times)[RUNS // 2]
        print(
            f"Update 1 row ({size_after_update - size_before:+d} bytes, "
            f"rewrote {size_after_update:,} bytes): "
            f"runs={[round(t, 3) for t in update_times]} s, "
            f"median={median_update:.3f} s"
        )

        delete_times: list[float] = []
        size_after_first_delete = 0
        for idx, target in enumerate(DELETE_TARGETS):
            t0 = time.perf_counter()
            deleted = (
                db.table("books").where("title", "=", target).delete()
            )
            delete_times.append(time.perf_counter() - t0)
            assert deleted == 1
            if idx == 0:
                size_after_first_delete = csv_path.stat().st_size

        median_delete = sorted(delete_times)[len(delete_times) // 2]
        print(
            f"Delete 1 row "
            f"({size_after_first_delete - size_after_update:+d} bytes, "
            f"rewrote {size_after_first_delete:,} bytes): "
            f"runs={[round(t, 3) for t in delete_times]} s, "
            f"median={median_delete:.3f} s"
        )


if __name__ == "__main__":
    main()
