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
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                company         TEXT    NOT NULL,
                role            TEXT    NOT NULL,
                source          TEXT    NOT NULL,
                source_url      TEXT,
                date_applied    DATE,
                status          TEXT    NOT NULL DEFAULT 'applied',
                last_updated    TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                notes           TEXT,
                created_at      TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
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

            CREATE INDEX IF NOT EXISTS idx_applications_status
                ON applications(status);
            CREATE INDEX IF NOT EXISTS idx_applications_company
                ON applications(company);
            CREATE INDEX IF NOT EXISTS idx_emails_processed
                ON emails(processed);
            CREATE INDEX IF NOT EXISTS idx_status_history_app
                ON status_history(application_id);
        """)
    print(f"[db] Initialised at {DB_PATH}")


def upsert_application(
    company: str,
    role: str,
    source: str,
    date_applied: str | None = None,
    status: str = "applied",
    source_url: str | None = None,
    notes: str | None = None,
) -> tuple[int, bool]:
    now = datetime.utcnow().isoformat()
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT id, status FROM applications WHERE company=? AND role=? AND date_applied=?",
            (company, role, date_applied),
        )
        row = cur.fetchone()

        if row is None:
            cur = conn.execute(
                """INSERT INTO applications
                   (company, role, source, source_url, date_applied, status, notes, last_updated)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (company, role, source, source_url, date_applied, status, notes, now),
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
):
    """Update an application's status only if the email is newer than the last update."""
    now = datetime.utcnow().isoformat()
    with get_conn() as conn:
        cur = conn.execute("SELECT status, last_updated FROM applications WHERE id=?", (app_id,))
        row = cur.fetchone()
        if row is None:
            return
        old_status = row["status"]
        if old_status == new_status:
            return
        # Skip update if this email is older than the last recorded status change
        if email_date and row["last_updated"]:
            if email_date[:19] < row["last_updated"][:19]:
                return
        conn.execute(
            """INSERT INTO status_history (application_id, old_status, new_status, source, snippet)
               VALUES (?,?,?,?,?)""",
            (app_id, old_status, new_status, source, snippet),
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
