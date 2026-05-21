"""
linkedin_import.py — Import a LinkedIn Job Applications CSV export into job_tracker.

Usage:
    python linkedin_import.py "Job Applications.csv"
"""

import argparse
import csv
import sys
from pathlib import Path

import database as db

# LinkedIn CSV column names (case-insensitive lookup)
COL_COMPANY  = "company name"
COL_ROLE     = "job title"
COL_DATE     = "application date"
COL_URL      = "job url"


def _find_col(headers: list[str], target: str) -> str | None:
    """Return the actual header that matches target (case-insensitive), or None."""
    for h in headers:
        if h.strip().lower() == target:
            return h
    return None


def load_csv(path: Path) -> list[dict]:
    with path.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        return list(reader), reader.fieldnames or []


def import_file(csv_path: Path, dry_run: bool = False):
    if not csv_path.exists():
        print(f"File not found: {csv_path}")
        sys.exit(1)

    rows, raw_headers = load_csv(csv_path)

    # Detect columns
    col_company = _find_col(raw_headers, COL_COMPANY)
    col_role    = _find_col(raw_headers, COL_ROLE)
    col_date    = _find_col(raw_headers, COL_DATE)
    col_url     = _find_col(raw_headers, COL_URL)

    missing = [name for name, col in [("Company Name", col_company), ("Job Title", col_role)] if col is None]
    if missing:
        print(f"Could not find required columns: {missing}")
        print(f"Columns found in file: {raw_headers}")
        sys.exit(1)

    db.init_db()

    added = updated = skipped = 0

    for row in rows:
        company = (row.get(col_company) or "").strip()
        role    = (row.get(col_role)    or "").strip()
        date    = (row.get(col_date)    or "").strip() if col_date else None
        url     = (row.get(col_url)     or "").strip() if col_url else None

        if not company or not role:
            skipped += 1
            continue

        # Normalise date to YYYY-MM-DD
        # LinkedIn exports dates like "3/9/26, 7:15 AM" or "3/9/2026"
        if date and "/" in date:
            # Strip time component ("3/9/26, 7:15 AM" → "3/9/26")
            date_part = date.split(",")[0].strip()
            parts = date_part.split("/")
            if len(parts) == 3:
                d, m, y = parts
                # Handle 2-digit year
                if len(y) == 2:
                    y = "20" + y
                date = f"{y}-{m.zfill(2)}-{d.zfill(2)}"

        if dry_run:
            print(f"  [dry-run] {company} — {role} ({date})")
            added += 1
            continue

        app_id, is_new = db.upsert_application(
            company=company,
            role=role,
            source="linkedin",
            date_applied=date or None,
            status="applied",
            source_url=url or None,
        )

        if is_new:
            added += 1
            print(f"  [added]   id={app_id}  {company} — {role}")
        else:
            updated += 1
            print(f"  [exists]  id={app_id}  {company} — {role}")

    print(f"\nDone — {added} added, {updated} already existed, {skipped} skipped (blank rows)")


def main():
    parser = argparse.ArgumentParser(description="Import LinkedIn job application CSV into job_tracker.")
    parser.add_argument("csv_file", help="Path to the LinkedIn 'Job Applications.csv' export file.")
    parser.add_argument("--dry-run", action="store_true", help="Preview rows without writing to the database.")
    args = parser.parse_args()

    import_file(Path(args.csv_file), dry_run=args.dry_run)


if __name__ == "__main__":
    main()
