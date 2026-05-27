"""
cli.py — Command-line interface for job_tracker
"""

import argparse
import sys
from datetime import date

import database as db


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------

STATUS_ORDER = ["applied", "screening", "interview", "offer", "rejected", "withdrawn", "network conversation", "expired"]

_COL_WIDTHS = {"id": 5, "company": 22, "role": 26, "status": 12, "date_applied": 12, "last_updated": 19}


def _trunc(s: str, width: int) -> str:
    s = s or ""
    return s if len(s) <= width else s[: width - 1] + "…"


def _header():
    row = (
        f"{'ID':<{_COL_WIDTHS['id']}}"
        f"{'Company':<{_COL_WIDTHS['company']}}"
        f"{'Role':<{_COL_WIDTHS['role']}}"
        f"{'Status':<{_COL_WIDTHS['status']}}"
        f"{'Applied':<{_COL_WIDTHS['date_applied']}}"
        f"Last updated"
    )
    print(row)
    print("-" * len(row))


def _print_row(app: dict):
    print(
        f"{app['id']:<{_COL_WIDTHS['id']}}"
        f"{_trunc(app['company'], _COL_WIDTHS['company']):<{_COL_WIDTHS['company']}}"
        f"{_trunc(app['role'],    _COL_WIDTHS['role']):<{_COL_WIDTHS['role']}}"
        f"{app['status']:<{_COL_WIDTHS['status']}}"
        f"{(app['date_applied'] or ''):<{_COL_WIDTHS['date_applied']}}"
        f"{app['last_updated'][:19]}"
    )


# ---------------------------------------------------------------------------
# Subcommand handlers
# ---------------------------------------------------------------------------

def cmd_init(_args):
    db.init_db()


def cmd_add(args):
    applied = args.date or date.today().isoformat()
    app_id, is_new = db.upsert_application(
        company=args.company,
        role=args.role,
        source=args.source,
        date_applied=applied,
        status=args.status,
        source_url=args.url,
        notes=args.notes,
    )
    tag = "Added" if is_new else "Updated"
    print(f"[{tag}] id={app_id}  {args.company} — {args.role}  ({args.status})")


def cmd_list(args):
    apps = db.get_all_applications()
    if args.status:
        apps = [a for a in apps if a["status"] == args.status]
    if not apps:
        print("No applications found.")
        return
    _header()
    for app in apps:
        _print_row(app)
    print(f"\n{len(apps)} application(s)")


def cmd_update(args):
    with db.get_conn() as conn:
        cur = conn.execute("SELECT * FROM applications WHERE id=?", (args.id,))
        row = cur.fetchone()
    if row is None:
        print(f"No application with id={args.id}")
        sys.exit(1)

    app = dict(row)
    _, _ = db.upsert_application(
        company=app["company"],
        role=app["role"],
        source=args.source or app["source"],
        date_applied=app["date_applied"],
        status=args.status,
        source_url=app["source_url"],
        notes=args.notes if args.notes is not None else app["notes"],
    )
    print(f"[Updated] id={args.id}  status → {args.status}")


def cmd_show(args):
    with db.get_conn() as conn:
        cur = conn.execute("SELECT * FROM applications WHERE id=?", (args.id,))
        row = cur.fetchone()
        if row is None:
            print(f"No application with id={args.id}")
            sys.exit(1)
        app = dict(row)

        history = conn.execute(
            "SELECT * FROM status_history WHERE application_id=? ORDER BY changed_at",
            (args.id,),
        ).fetchall()

    print(f"\n{'─'*50}")
    print(f"  ID          : {app['id']}")
    print(f"  Company     : {app['company']}")
    print(f"  Role        : {app['role']}")
    print(f"  Status      : {app['status']}")
    print(f"  Source      : {app['source']}")
    print(f"  Applied     : {app['date_applied'] or '—'}")
    print(f"  Last updated: {app['last_updated'][:19]}")
    if app["source_url"]:
        print(f"  URL         : {app['source_url']}")
    if app["notes"]:
        print(f"  Notes       : {app['notes']}")

    if history:
        print(f"\n  Status history:")
        for h in history:
            print(f"    {h['changed_at'][:19]}  {h['old_status'] or '—':12} → {h['new_status']}")
    print(f"{'─'*50}\n")


def cmd_stats(_args):
    counts = db.get_status_counts()
    total = sum(counts.values())
    print(f"\nJob applications — {total} total\n")
    for status in STATUS_ORDER:
        n = counts.get(status, 0)
        bar = "█" * n
        print(f"  {status:<12} {n:>3}  {bar}")
    # Print any unexpected statuses not in the standard list
    for status, n in counts.items():
        if status not in STATUS_ORDER:
            print(f"  {status:<12} {n:>3}")
    print()


# ---------------------------------------------------------------------------
# Argument parser
# ---------------------------------------------------------------------------

SOURCES = ["linkedin", "indeed", "email", "manual"]
STATUSES = ["applied", "screening", "interview", "offer", "rejected", "withdrawn", "network conversation", "expired"]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="job_tracker",
        description="Track job applications from the command line.",
    )
    sub = parser.add_subparsers(dest="command", metavar="command")
    sub.required = True

    # init
    sub.add_parser("init", help="Initialise (or re-check) the database.")

    # add
    p_add = sub.add_parser("add", help="Add or update an application.")
    p_add.add_argument("--company", "-c", required=True)
    p_add.add_argument("--role", "-r", required=True)
    p_add.add_argument("--source", "-s", required=True, choices=SOURCES)
    p_add.add_argument("--status", default="applied", choices=STATUSES)
    p_add.add_argument("--date", "-d", help="Date applied (YYYY-MM-DD). Defaults to today.")
    p_add.add_argument("--url", help="Source URL.")
    p_add.add_argument("--notes", "-n", help="Free-text notes.")

    # list
    p_list = sub.add_parser("list", help="List applications.")
    p_list.add_argument("--status", choices=STATUSES, help="Filter by status.")

    # update
    p_update = sub.add_parser("update", help="Update status (and optionally notes) of an application.")
    p_update.add_argument("id", type=int, help="Application ID.")
    p_update.add_argument("--status", required=True, choices=STATUSES)
    p_update.add_argument("--notes", help="Replace notes.")
    p_update.add_argument("--source", choices=SOURCES, help="Source of the update.")

    # show
    p_show = sub.add_parser("show", help="Show full details of one application.")
    p_show.add_argument("id", type=int, help="Application ID.")

    # stats
    sub.add_parser("stats", help="Show a status breakdown.")

    return parser


HANDLERS = {
    "init": cmd_init,
    "add": cmd_add,
    "list": cmd_list,
    "update": cmd_update,
    "show": cmd_show,
    "stats": cmd_stats,
}


if __name__ == "__main__":
    parser = build_parser()
    args = parser.parse_args()
    HANDLERS[args.command](args)
