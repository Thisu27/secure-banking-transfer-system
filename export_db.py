"""
export_db.py
------------
Exports every table of the BDB SQLite database to a CSV file (one file per
table) so the database contents can be submitted as a supporting document.

Run with (while or after the BDB server has been used):
    python3 export_db.py
    python3 export_db.py --db-file bdb_data.sqlite3 --out-dir db_export
"""
import argparse
import csv
import os
import sqlite3


def main():
    parser = argparse.ArgumentParser(description="Export BDB tables to CSV")
    parser.add_argument("--db-file", default="bdb_data.sqlite3")
    parser.add_argument("--out-dir", default="db_export")
    args = parser.parse_args()

    if not os.path.exists(args.db_file):
        raise SystemExit(f"Database file '{args.db_file}' not found.")
    os.makedirs(args.out_dir, exist_ok=True)

    conn = sqlite3.connect(args.db_file)
    tables = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%';")]
    for table in tables:
        cur = conn.execute(f"SELECT * FROM {table};")
        headers = [d[0] for d in cur.description]
        path = os.path.join(args.out_dir, f"{table}.csv")
        with open(path, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(headers)
            writer.writerows(cur.fetchall())
        print(f"Exported {table} -> {path}")
    conn.close()


if __name__ == "__main__":
    main()
