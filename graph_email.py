"""
graph_email.py — Fetch job emails via Microsoft Graph API and update job_tracker.
Uses Claude AI to classify emails accurately.

First run: opens a browser to log in to your Microsoft account.
Subsequent runs: uses cached token automatically.

Usage:
    python graph_email.py            # process new emails
    python graph_email.py --dry-run  # preview without writing to DB
    python graph_email.py --weeks 6  # scan further back (default: 3)
"""

import argparse
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import anthropic
import msal
import requests
from html.parser import HTMLParser

import database as db


class _HTMLTextExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self.text = []

    def handle_data(self, data):
        self.text.append(data)

    def get_text(self):
        return " ".join(self.text).strip()


def _strip_html(html: str) -> str:
    parser = _HTMLTextExtractor()
    try:
        parser.feed(html)
        return parser.get_text()
    except Exception:
        return html

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

SCOPES         = ["Mail.Read"]
AUTHORITY      = "https://login.microsoftonline.com/consumers"
GRAPH_ENDPOINT = "https://graph.microsoft.com/v1.0"
TOKEN_CACHE    = Path(__file__).parent / "token_cache.json"
PAGE_SIZE      = 50

VALID_STATUSES = ["applied", "screening", "interview", "offer", "rejected", "withdrawn", "network conversation", "expired"]

# ---------------------------------------------------------------------------
# Claude AI classification
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = """\
You are a job application email classifier. Your job is to identify emails about jobs the user has ALREADY APPLIED FOR — not job alerts, listings, or recommendations.

Given an email subject and body preview, determine:
1. Is this email about an active job application the user submitted?
   - YES: application confirmations, recruiter outreach about a specific role, interview invites, offers, rejections
   - NO: job alert digests, "jobs you might like", job board newsletters, promotional emails, general career advice
2. If yes, what is the current application status?
3. What company is the email from (the hiring company, not the job board)?
4. What is the specific job title being applied for?

Valid statuses:
- applied: confirmation that an application was received
- screening: initial recruiter outreach about a specific role the user applied for
- interview: invitation or scheduling for an interview
- offer: a job offer is being extended
- rejected: the application was declined or not moving forward
- withdrawn: the candidate withdrew their application
- network conversation: an informal networking chat or coffee chat, not a formal application
- expired: the job posting closed or the application window passed with no response

Respond with JSON only, no explanation:
{
  "is_job_related": true or false,
  "status": "one of the valid statuses or null if unclear",
  "company": "the hiring company name or null if not detectable",
  "role": "job title or role or null if not detectable"
}"""


def classify_email(client: anthropic.Anthropic, subject: str, body: str, sender: str = "", retries: int = 2) -> dict:
    """Use Claude to classify an email. Returns dict with is_job_related, status, company, role."""
    for attempt in range(retries + 1):
        try:
            message = client.messages.create(
                model="claude-haiku-4-5",
                max_tokens=256,
                timeout=15.0,
                system=SYSTEM_PROMPT,
                messages=[
                    {
                        "role": "user",
                        "content": f"From: {sender}\nSubject: {subject}\n\nBody:\n{body[:1500]}"
                    }
                ],
            )
            raw = message.content[0].text.strip()
            # Strip markdown code blocks if present
            if raw.startswith("```"):
                raw = re.sub(r"```(?:json)?\n?", "", raw).strip()
            result = json.loads(raw)
            # Validate status
            if result.get("status") not in VALID_STATUSES:
                result["status"] = None
            return result
        except Exception as e:
            if attempt < retries:
                print(f"  [claude retry {attempt + 1}] {e}")
            else:
                print(f"  [claude error] {e} — falling back to keyword match")
                return _keyword_fallback(subject, body)


def _keyword_fallback(subject: str, body: str) -> dict:
    """Simple keyword fallback if Claude call fails."""
    text = (subject + " " + body).lower()
    job_keywords = ["application", "applied", "interview", "offer", "position",
                    "recruiter", "hiring", "unfortunately", "regret", "screening"]
    is_job = any(kw in text for kw in job_keywords)

    status = None
    if "offer" in text:
        status = "offer"
    elif any(w in text for w in ["unfortunately", "not moving forward", "not selected", "we regret"]):
        status = "rejected"
    elif "interview" in text:
        status = "interview"
    elif "screening" in text or "recruiter" in text:
        status = "screening"

    return {"is_job_related": is_job, "status": status, "company": None}


# ---------------------------------------------------------------------------
# Application matching
# ---------------------------------------------------------------------------

def _normalize(s: str) -> str:
    """Lowercase and strip punctuation/spaces for fuzzy matching."""
    return re.sub(r"[^a-z0-9]", "", s.lower())


def _match_application(sender: str, subject: str, company_hint: str | None, role_hint: str | None = None) -> int | None:
    """Try to match an email to an existing application.

    Matching priority:
    1. Company + role (most specific)
    2. Company name alone (fuzzy)
    3. Sender domain
    4. Company name in subject
    """
    domain_match = re.search(r"@([\w\-]+)\.", sender.lower())
    sender_domain = domain_match.group(1) if domain_match else None
    hint_norm  = _normalize(company_hint) if company_hint else None
    role_norm  = _normalize(role_hint) if role_hint else None

    apps = db.get_all_applications()
    best_match = None

    for app in apps:
        company_norm = _normalize(app["company"])
        app_role_norm = _normalize(app["role"])

        company_matches = (
            (hint_norm and (hint_norm in company_norm or company_norm in hint_norm)) or
            (sender_domain and _normalize(sender_domain) in company_norm) or
            (_normalize(app["company"]) in _normalize(subject))
        )

        if not company_matches:
            continue

        # Prefer company + role match over company alone
        if role_norm and role_norm in app_role_norm:
            return app["id"]  # Best possible match

        # Company-only match — keep as fallback
        if best_match is None:
            best_match = app["id"]

    return best_match


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

def _load_cache() -> msal.SerializableTokenCache:
    cache = msal.SerializableTokenCache()
    if TOKEN_CACHE.exists():
        cache.deserialize(TOKEN_CACHE.read_text())
    return cache


def _save_cache(cache: msal.SerializableTokenCache):
    if cache.has_state_changed:
        TOKEN_CACHE.write_text(cache.serialize())


def get_access_token(client_id: str) -> str:
    cache = _load_cache()
    app = msal.PublicClientApplication(client_id, authority=AUTHORITY, token_cache=cache)

    accounts = app.get_accounts()
    result = None
    if accounts:
        result = app.acquire_token_silent(SCOPES, account=accounts[0])

    if not result:
        flow = app.initiate_device_flow(scopes=SCOPES)
        if "user_code" not in flow:
            print("Failed to create device flow:", flow.get("error_description"))
            sys.exit(1)
        print("\n" + flow["message"])
        print("Waiting for you to sign in...\n")
        result = app.acquire_token_by_device_flow(flow)

    _save_cache(cache)

    if "access_token" not in result:
        print("Auth failed:", result.get("error_description", result))
        sys.exit(1)

    return result["access_token"]


# ---------------------------------------------------------------------------
# Graph API helpers
# ---------------------------------------------------------------------------

def fetch_messages(token: str, weeks_back: int = 3) -> list[dict]:
    """Fetch all emails from the past `weeks_back` weeks, paginating through all results."""
    since = (datetime.now(timezone.utc) - timedelta(weeks=weeks_back)).strftime("%Y-%m-%dT%H:%M:%SZ")
    headers = {"Authorization": f"Bearer {token}"}
    params  = {
        "$top":    PAGE_SIZE,
        "$select": "id,subject,from,receivedDateTime,body,bodyPreview,isRead",
        "$filter": f"receivedDateTime ge {since}",
        "$orderby": "receivedDateTime desc",
    }

    all_messages = []
    url = f"{GRAPH_ENDPOINT}/me/messages"

    while url:
        resp = requests.get(url, headers=headers, params=params)
        resp.raise_for_status()
        data = resp.json()
        all_messages.extend(data.get("value", []))
        url = data.get("@odata.nextLink")
        params = {}

    return all_messages


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def _load_env():
    env_file = Path(__file__).parent / ".env"
    if env_file.exists():
        with open(env_file) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, _, v = line.partition("=")
                    os.environ.setdefault(k.strip(), v.strip())


def process(dry_run: bool = False, weeks_back: int = 3):
    _load_env()
    db.init_db()

    client_id   = os.environ.get("CLIENT_ID", "").strip()
    anthropic_key = os.environ.get("ANTHROPIC_API_KEY", "").strip()

    if not client_id:
        print("Missing CLIENT_ID in .env file.")
        sys.exit(1)
    if not anthropic_key:
        print("Missing ANTHROPIC_API_KEY in .env file.")
        sys.exit(1)

    ai_client = anthropic.Anthropic(api_key=anthropic_key)
    token      = get_access_token(client_id)
    messages   = fetch_messages(token, weeks_back=weeks_back)
    print(f"[email] Fetched {len(messages)} message(s) from the last {weeks_back} week(s)\n")

    added = skipped = 0

    # Blocklist: senders that only send job alerts, never application updates
    ALERT_SENDER_BLOCKLIST = [
        "jobalert.indeed.com", "indeed.com", "dice.com", "linkedin.com",
        "glassdoor.com", "ziprecruiter.com", "monster.com", "careerbuilder.com",
        "simplyhired.com", "jobcase.com", "snagajob.com", "lensa.com",
        "talent.com", "builtin.com", "wellfound.com", "levels.fyi",
        # Promotional / non-job emails with job-like language
        "email.enterprise.com", "enterprise.com",
    ]

    # Pre-filter keywords before sending to Claude (saves API calls)
    JOB_PREFILTER = [
        "application", "applied", "interview", "offer", "position", "role",
        "recruiter", "hiring", "unfortunately", "regret", "screening",
        "phone screen", "next steps", "background check", "onboarding",
        "job", "career", "candidate", "resume",
    ]

    candidates = []
    for msg in messages:
        subject  = msg.get("subject") or ""
        body_obj = msg.get("body", {})
        raw      = body_obj.get("content", "") or msg.get("bodyPreview") or ""
        if body_obj.get("contentType", "").lower() == "html":
            raw = _strip_html(raw)
        body    = raw[:2000]
        sender  = msg.get("from", {}).get("emailAddress", {}).get("address", "").lower()
        text    = (subject + " " + body).lower()

        # Skip known job alert senders
        if any(domain in sender for domain in ALERT_SENDER_BLOCKLIST):
            continue

        if any(kw in text for kw in JOB_PREFILTER):
            candidates.append(msg)

    print(f"[email] {len(candidates)} look job-related — classifying with Claude...\n")

    for i, msg in enumerate(candidates, 1):
        print(f"[{i}/{len(candidates)}]", end=" ", flush=True)
        subject  = msg.get("subject") or ""
        sender   = msg.get("from", {}).get("emailAddress", {}).get("address", "")
        received = msg.get("receivedDateTime", "")
        msg_id   = msg.get("id", "")

        # Use full body text — fall back to bodyPreview if unavailable
        body_obj = msg.get("body", {})
        raw_body = body_obj.get("content", "") or msg.get("bodyPreview") or ""
        if body_obj.get("contentType", "").lower() == "html":
            raw_body = _strip_html(raw_body)
        body = raw_body[:2000]  # send up to 2000 chars to Claude

        # Classify with Claude
        classification = classify_email(ai_client, subject, body, sender=sender)

        if not classification["is_job_related"]:
            skipped += 1
            continue

        status  = classification["status"]
        company = classification["company"]
        role    = classification["role"]

        # Fallback: extract company from sender domain if Claude couldn't detect it
        if not company:
            domain_match = re.search(r"@([\w\-]+)\.", sender.lower())
            if domain_match:
                domain = domain_match.group(1)
                # Skip generic domains
                if domain not in ("gmail", "yahoo", "hotmail", "outlook", "icloud", "me", "noreply", "no-reply"):
                    company = domain.capitalize()

        print(f"  From   : {sender[:60]}")
        print(f"  Subject: {subject[:70]}")
        print(f"  Company: {company or '(not detected)'}")
        print(f"  Role   : {role or '(not detected)'}")
        print(f"  Status : {status or '(unclear)'}")

        if dry_run:
            print("  [dry-run] skipping DB write\n")
            added += 1
            continue

        # Insert email — get existing ID if already in DB
        email_id = db.insert_email(
            message_id=msg_id,
            subject=subject,
            sender=sender,
            received_at=received,
            body_snippet=(subject + " " + body)[:500],
        )
        is_new_email = email_id is not None
        if not is_new_email:
            # Look up the existing email record
            with db.get_conn() as conn:
                row = conn.execute(
                    "SELECT id, application_id FROM emails WHERE message_id=?", (msg_id,)
                ).fetchone()
            if row:
                email_id = row["id"]
                if row["application_id"]:
                    # Already linked to an application — skip
                    print(f"  [skip] already processed\n")
                    skipped += 1
                    continue

        # Match or create application
        app_id = _match_application(sender, subject, company, role)

        if app_id:
            if status:
                db.upsert_application_status(app_id, status, source="email",
                                             snippet=(subject + " " + body)[:200],
                                             email_date=received,
                                             override_date=received)
                print(f"  [matched] application id={app_id} → {status}")
        elif company:
            # Create application even if role is unknown
            app_id, is_new = db.upsert_application(
                company=company,
                role=role or "Unknown Role",
                source="email",
                date_applied=received[:10] if received else None,
                status=status or "applied",
                notes=f"Auto-created from email: {subject[:100]}",
                timestamp=received,
            )
            print(f"  [created] application id={app_id}  {company} — {role or 'Unknown Role'} ({status or 'applied'})")
        else:
            print(f"  [no match] couldn't identify company/role")

        if email_id:
            db.mark_email_processed(email_id, app_id)
        print(f"  [saved] email id={email_id}\n")
        added += 1

    print(f"Done — {added} processed, {skipped} skipped (not job-related or duplicate)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Fetch job emails via Microsoft Graph API.")
    parser.add_argument("--dry-run", action="store_true", help="Preview without writing to DB.")
    parser.add_argument("--weeks",   type=int, default=3, help="How many weeks back to scan (default: 3).")
    args = parser.parse_args()
    process(dry_run=args.dry_run, weeks_back=args.weeks)
