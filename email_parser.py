"""
email_parser.py — Fetch job-related emails from Outlook and update job_tracker.

Setup:
    Set these environment variables (or create a .env file):
        EMAIL_ADDRESS   your Outlook address
        EMAIL_PASSWORD  your Outlook App Password

Usage:
    python email_parser.py            # process new emails
    python email_parser.py --dry-run  # preview without writing to DB
"""

import argparse
import email
import imaplib
import os
import re
import sys
from datetime import datetime
from email.header import decode_header

import database as db

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

IMAP_SERVER = "imap-mail.outlook.com"
IMAP_PORT   = 993
MAILBOX     = "INBOX"
MAX_EMAILS  = 100  # max to fetch per run

# ---------------------------------------------------------------------------
# Keyword maps
# ---------------------------------------------------------------------------

JOB_KEYWORDS = [
    "application", "applied", "your application", "thank you for applying",
    "position", "role", "opportunity", "job", "hiring", "recruiter",
    "interview", "offer", "unfortunately", "regret", "not selected",
    "not moving forward", "screening", "phone screen", "next steps",
    "background check", "onboarding",
]

STATUS_KEYWORDS: list[tuple[str, list[str]]] = [
    ("offer",      ["offer letter", "pleased to offer", "we'd like to offer", "job offer"]),
    ("rejected",   ["unfortunately", "not moving forward", "not selected", "other candidates",
                    "we regret", "will not be", "won't be moving", "decided to move forward with other"]),
    ("interview",  ["interview", "schedule a call", "phone screen", "video call",
                    "speak with you", "next steps", "meet with"]),
    ("screening",  ["screening", "initial call", "recruiter", "first step", "pre-screen"]),
]

# ---------------------------------------------------------------------------
# Email utilities
# ---------------------------------------------------------------------------

def _decode_str(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    parts = decode_header(value)
    out = []
    for part, enc in parts:
        if isinstance(part, bytes):
            out.append(part.decode(enc or "utf-8", errors="replace"))
        else:
            out.append(part)
    return " ".join(out)


def _get_body(msg: email.message.Message) -> str:
    """Extract plain-text body (first 1000 chars)."""
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain":
                payload = part.get_payload(decode=True)
                if payload:
                    return payload.decode("utf-8", errors="replace")[:1000]
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            return payload.decode("utf-8", errors="replace")[:1000]
    return ""


def _is_job_related(subject: str, body: str) -> bool:
    text = (subject + " " + body).lower()
    return any(kw in text for kw in JOB_KEYWORDS)


def _infer_status(subject: str, body: str) -> str | None:
    text = (subject + " " + body).lower()
    for status, keywords in STATUS_KEYWORDS:
        if any(kw in text for kw in keywords):
            return status
    return None


def _parse_date(date_str: str) -> str:
    """Try to return an ISO timestamp from an email Date header."""
    try:
        from email.utils import parsedate_to_datetime
        return parsedate_to_datetime(date_str).isoformat()
    except Exception:
        return datetime.utcnow().isoformat()


# ---------------------------------------------------------------------------
# IMAP connection
# ---------------------------------------------------------------------------

def connect() -> imaplib.IMAP4_SSL:
    address  = os.environ.get("EMAIL_ADDRESS")
    password = os.environ.get("EMAIL_PASSWORD")

    if not address or not password:
        print("Missing EMAIL_ADDRESS or EMAIL_PASSWORD environment variables.")
        print("Set them or create a .env file and load it before running.")
        sys.exit(1)

    print(f"[email] Connecting to {IMAP_SERVER} as {address} ...")
    imap = imaplib.IMAP4_SSL(IMAP_SERVER, IMAP_PORT)
    imap.login(address, password)
    return imap


def fetch_emails(imap: imaplib.IMAP4_SSL) -> list[dict]:
    imap.select(MAILBOX)
    _, data = imap.search(None, "UNSEEN")
    ids = data[0].split()[-MAX_EMAILS:]  # newest MAX_EMAILS unseen

    results = []
    for uid in ids:
        _, msg_data = imap.fetch(uid, "(RFC822)")
        raw = msg_data[0][1]
        msg = email.message_from_bytes(raw)

        results.append({
            "message_id": msg.get("Message-ID", ""),
            "subject":    _decode_str(msg.get("Subject", "")),
            "sender":     _decode_str(msg.get("From", "")),
            "received_at": _parse_date(msg.get("Date", "")),
            "body":       _get_body(msg),
        })

    return results


# ---------------------------------------------------------------------------
# Main processing loop
# ---------------------------------------------------------------------------

def process(dry_run: bool = False):
    # Load .env if present
    env_file = os.path.join(os.path.dirname(__file__), ".env")
    if os.path.exists(env_file):
        with open(env_file) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, _, v = line.partition("=")
                    os.environ.setdefault(k.strip(), v.strip())

    db.init_db()
    imap = connect()

    emails = fetch_emails(imap)
    imap.logout()

    print(f"[email] Fetched {len(emails)} unseen email(s)\n")

    added = skipped = 0

    for e in emails:
        subject = e["subject"]
        body    = e["body"]
        snippet = (subject + " " + body[:300]).strip()

        if not _is_job_related(subject, body):
            skipped += 1
            continue

        status = _infer_status(subject, body)

        print(f"  From   : {e['sender'][:60]}")
        print(f"  Subject: {subject[:70]}")
        print(f"  Status : {status or '(no match — stored as-is)'}")

        if dry_run:
            print("  [dry-run] skipping DB write\n")
            added += 1
            continue

        email_id = db.insert_email(
            message_id=e["message_id"],
            subject=subject,
            sender=e["sender"],
            received_at=e["received_at"],
            body_snippet=snippet[:500],
        )

        if email_id is None:
            print("  [skip] already in DB\n")
            skipped += 1
            continue

        # Try to match an existing application by sender domain / subject keywords
        app_id = _match_application(e["sender"], subject)
        if app_id and status:
            db.upsert_application_status(app_id, status, source="email", snippet=snippet[:200])
            print(f"  [matched] application id={app_id} → {status}")

        db.mark_email_processed(email_id, app_id)
        print(f"  [saved] email id={email_id}\n")
        added += 1

    print(f"Done — {added} processed, {skipped} skipped (not job-related or duplicate)")


def _match_application(sender: str, subject: str) -> int | None:
    """Try to find a matching application by company name in subject or sender domain."""
    domain_match = re.search(r"@([\w\-]+)\.", sender.lower())
    company_hint = domain_match.group(1) if domain_match else None

    apps = db.get_all_applications()
    for app in apps:
        company = app["company"].lower()
        if company_hint and company_hint in company:
            return app["id"]
        if company in subject.lower():
            return app["id"]
    return None


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Fetch job emails and update job_tracker.")
    parser.add_argument("--dry-run", action="store_true", help="Preview without writing to DB.")
    args = parser.parse_args()
    process(dry_run=args.dry_run)
