"""
database.py — SQLite schema and query helpers for job_tracker
"""

import sqlite3
from datetime import datetime
from pathlib import Path

DB_PATH = Path(__file__).parent / "job_tracker.db"


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db():
    """Create all tables if they don't exist."""
    with get_conn() as conn:
        conn.executescript("""
            -- Core applications table
            CREATE TABLE IF NOT EXISTS applications (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                company             TEXT    NOT NULL,
                role                TEXT    NOT NULL,
                source              TEXT    NOT NULL,
                source_url          TEXT,
                date_applied        DATE,
                status              TEXT    NOT NULL DEFAULT 'applied',
                last_updated        TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                notes               TEXT,
                follow_up_activity  TEXT,
                followed_up_date    DATE,
                created_at          TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(company, role, date_applied)
            );

            CREATE TABLE IF NOT EXISTS status_history (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                application_id  INTEGER NOT NULL REFERENCES applications(id),
                old_status      TEXT,
                new_status      TEXT    NOT NULL,
                changed_at      TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                source          TEXT,
                snippet         TEXT
            );

            CREATE TABLE IF NOT EXISTS emails (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                application_id  INTEGER REFERENCES applications(id),
                message_id      TEXT    UNIQUE,
                subject         TEXT,
                sender          TEXT,
                received_at     TIMESTAMP,
                body_snippet    TEXT,
                processed       INTEGER NOT NULL DEFAULT 0,
                created_at      TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS scrape_runs (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                source          TEXT    NOT NULL,
                started_at      TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                finished_at     TIMESTAMP,
                status          TEXT,
                records_added   INTEGER DEFAULT 0,
                records_updated INTEGER DEFAULT 0,
                error_message   TEXT
            );

            -- Saved job listings for proactive recruiting
            CREATE TABLE IF NOT EXISTS saved_listings (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                url         TEXT    NOT NULL,
                company     TEXT,
                role        TEXT,
                notes       TEXT,
                priority    TEXT    NOT NULL DEFAULT 'medium',  -- high | medium | low
                status      TEXT    NOT NULL DEFAULT 'saved',   -- saved | applied | dismissed
                added_at    TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE INDEX IF NOT EXISTS idx_applications_status
                ON applications(status);
            CREATE INDEX IF NOT EXISTS idx_applications_company
                ON applications(company);
            CREATE INDEX IF NOT EXISTS idx_emails_processed
                ON emails(processed);
            CREATE INDEX IF NOT EXISTS idx_status_history_app
                ON status_history(application_id);
            CREATE INDEX IF NOT EXISTS idx_saved_listings_status
                ON saved_listings(status);
        """)
        # Migrate existing databases: add new columns if they don't exist yet
        existing_cols = {row[1] for row in conn.execute("PRAGMA table_info(applications)")}
        migrations = [
            ("follow_up_activity", "TEXT"),
            ("followed_up_date",   "DATE"),
        ]
        for col, col_type in migrations:
            if col not in existing_cols:
                conn.execute(f"ALTER TABLE applications ADD COLUMN {col} {col_type}")
                print(f"[db] Migrated: added column applications.{col}")
    print(f"[db] Initialised at {DB_PATH}")


def upsert_application(
    company: str,
    role: str,
    source: str,
    date_applied: str | None = None,
    status: str = "applied",
    source_url: str | None = None,
    notes: str | None = None,
    timestamp: str | None = None,
    follow_up_activity: str | None = None,
    followed_up_date: str | None = None,
) -> tuple[int, bool]:
    now = timestamp or datetime.utcnow().isoformat()
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT id, status FROM applications WHERE company=? AND role=? AND date_applied=?",
            (company, role, date_applied),
        )
        row = cur.fetchone()

        if row is None:
            cur = conn.execute(
                """INSERT INTO applications
                   (company, role, source, source_url, date_applied, status, notes,
                    follow_up_activity, followed_up_date, last_updated)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (company, role, source, source_url, date_applied, status, notes,
                 follow_up_activity, followed_up_date, now),
            )
            return cur.lastrowid, True

        app_id = row["id"]
        old_status = row["status"]

        if old_status != status:
            conn.execute(
                """INSERT INTO status_history (application_id, old_status, new_status, source)
                   VALUES (?,?,?,?)""",
                (app_id, old_status, status, source),
            )
            conn.execute(
                "UPDATE applications SET status=?, last_updated=? WHERE id=?",
                (status, now, app_id),
            )

        return app_id, False


def upsert_application_status(
    app_id: int,
    new_status: str,
    source: str = "email",
    snippet: str | None = None,
    email_date: str | None = None,
    override_date: str | None = None,
):
    """Update an application's status and log the transition.

    override_date: use this timestamp for both the history entry and last_updated
                   (used for manual updates where the user supplies the date).
    email_date:    only update if this date is newer than the last recorded change.
    """
    now = override_date or datetime.utcnow().isoformat()
    with get_conn() as conn:
        cur = conn.execute("SELECT status, last_updated FROM applications WHERE id=?", (app_id,))
        row = cur.fetchone()
        if row is None:
            return
        old_status = row["status"]
        if old_status == new_status:
            return
        # For email updates, skip if the email is older than the last recorded change
        if not override_date and email_date and row["last_updated"]:
            if email_date[:19] < row["last_updated"][:19]:
                return
        conn.execute(
            """INSERT INTO status_history
               (application_id, old_status, new_status, source, snippet, changed_at)
               VALUES (?,?,?,?,?,?)""",
            (app_id, old_status, new_status, source, snippet, now),
        )
        conn.execute(
            "UPDATE applications SET status=?, last_updated=? WHERE id=?",
            (new_status, now, app_id),
        )


def get_all_applications() -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM applications ORDER BY last_updated DESC"
        ).fetchall()
    return [dict(r) for r in rows]


def get_status_counts() -> dict[str, int]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT status, COUNT(*) as n FROM applications GROUP BY status"
        ).fetchall()
    return {r["status"]: r["n"] for r in rows}


def insert_email(
    message_id: str,
    subject: str,
    sender: str,
    received_at: str,
    body_snippet: str,
    application_id: int | None = None,
) -> int | None:
    with get_conn() as conn:
        try:
            cur = conn.execute(
                """INSERT INTO emails
                   (message_id, subject, sender, received_at, body_snippet, application_id)
                   VALUES (?,?,?,?,?,?)""",
                (message_id, subject, sender, received_at, body_snippet, application_id),
            )
            return cur.lastrowid
        except sqlite3.IntegrityError:
            return None


def get_unprocessed_emails() -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM emails WHERE processed=0 ORDER BY received_at"
        ).fetchall()
    return [dict(r) for r in rows]


def mark_email_processed(email_id: int, application_id: int | None = None):
    with get_conn() as conn:
        conn.execute(
            "UPDATE emails SET processed=1, application_id=? WHERE id=?",
            (application_id, email_id),
        )


# ---------------------------------------------------------------------------
# Saved listings helpers
# ---------------------------------------------------------------------------

def get_saved_listings(priority: str | None = None) -> list[dict]:
    with get_conn() as conn:
        if priority:
            rows = conn.execute(
                "SELECT * FROM saved_listings WHERE priority=? ORDER BY added_at DESC",
                (priority,)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM saved_listings ORDER BY priority DESC, added_at DESC"
            ).fetchall()
    return [dict(r) for r in rows]


def add_saved_listing(url: str, company: str | None, role: str | None,
                      notes: str | None, priority: str = "medium") -> int:
    with get_conn() as conn:
        cur = conn.execute(
            """INSERT INTO saved_listings (url, company, role, notes, priority)
               VALUES (?,?,?,?,?)""",
            (url, company, role, notes, priority),
        )
        return cur.lastrowid


def update_saved_listing_status(listing_id: int, status: str):
    with get_conn() as conn:
        conn.execute(
            "UPDATE saved_listings SET status=? WHERE id=?", (status, listing_id)
        )


def delete_saved_listing(listing_id: int):
    with get_conn() as conn:
        conn.execute("DELETE FROM saved_listings WHERE id=?", (listing_id,))


# ---------------------------------------------------------------------------
# Scrape run logging
# ---------------------------------------------------------------------------

def start_scrape_run(source: str) -> int:
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO scrape_runs (source) VALUES (?)", (source,)
        )
        return cur.lastrowid


def finish_scrape_run(
    run_id: int,
    status: str,
    records_added: int = 0,
    records_updated: int = 0,
    error_message: str | None = None,
):
    now = datetime.utcnow().isoformat()
    with get_conn() as conn:
        conn.execute(
            """UPDATE scrape_runs
               SET finished_at=?, status=?, records_added=?, records_updated=?, error_message=?
               WHERE id=?""",
            (now, status, records_added, records_updated, error_message, run_id),
        )


if __name__ == "__main__":
    init_db()
    print("[db] Tables ready.")
