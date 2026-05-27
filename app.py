"""
app.py — Flask web dashboard for job_tracker
"""

from flask import Flask, render_template, request, redirect, url_for, flash
from datetime import date, datetime, timedelta
from itertools import groupby
import database as db

app = Flask(__name__)
app.secret_key = "job-tracker-secret"


@app.template_filter("fmtdate")
def fmtdate(value: str | None) -> str:
    """Format any recognisable date string as 'Mon DD, YYYY'."""
    d = _parse_date(value)
    return d.strftime("%b %d, %Y") if d else (value or "—")

STATUSES = ["applied", "screening", "interview", "offer", "rejected", "withdrawn", "network conversation", "expired"]
SOURCES  = ["linkedin", "indeed", "email", "manual"]

STATUS_COLORS = {
    "applied":              "primary",
    "screening":            "info",
    "interview":            "warning",
    "offer":                "success",
    "rejected":             "danger",
    "withdrawn":            "secondary",
    "network conversation": "dark",
    "expired":             "secondary",
}


@app.context_processor
def inject_globals():
    return {"status_colors": STATUS_COLORS, "statuses": STATUSES}


DATE_FORMATS = [
    "%Y-%m-%d",
    "%Y-%d-%m",   # swapped day/month fallback
    "%m/%d/%Y",
    "%d/%m/%Y",
    "%m/%d/%y",
    "%d/%m/%y",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%dT%H:%M:%SZ",
    "%B %d, %Y",
    "%b %d, %Y",
]


def _parse_date(date_str: str | None):
    """Try multiple formats and return a date object, or None."""
    if not date_str:
        return None
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(date_str[:len(fmt) + 2].strip(), fmt).date()
        except ValueError:
            continue
    return None


def _week_label(date_str: str | None) -> str:
    d = _parse_date(date_str)
    if not d:
        return "No date"
    monday = d - timedelta(days=d.weekday())
    return f"Week of {monday.strftime('%b %d, %Y')}"


def _week_sort_key(date_str: str | None) -> str:
    d = _parse_date(date_str)
    if not d:
        return "9999"
    monday = d - timedelta(days=d.weekday())
    return monday.isoformat()


@app.route("/")
def index():
    status_filter = request.args.get("status", "")
    search        = request.args.get("q", "").strip()
    view          = request.args.get("view", "list")  # list | week | activity

    apps = db.get_all_applications()

    if status_filter:
        apps = [a for a in apps if a["status"] == status_filter]
    if search:
        q = search.lower()
        apps = [a for a in apps if q in a["company"].lower() or q in a["role"].lower()]

    counts = db.get_status_counts()

    weeks = None
    if view == "week":
        apps_sorted = sorted(apps, key=lambda a: _week_sort_key(a["date_applied"]), reverse=True)
        weeks = []
        for key, group in groupby(apps_sorted, key=lambda a: _week_label(a["date_applied"])):
            weeks.append((key, list(group)))
    elif view == "activity":
        apps_sorted = sorted(apps, key=lambda a: _week_sort_key(a["last_updated"]), reverse=True)
        weeks = []
        for key, group in groupby(apps_sorted, key=lambda a: _week_label(a["last_updated"])):
            weeks.append((key, list(group)))

    return render_template("index.html", apps=apps, counts=counts,
                           status_filter=status_filter, search=search,
                           view=view, weeks=weeks)


@app.route("/add", methods=["GET", "POST"])
def add():
    if request.method == "POST":
        company            = request.form["company"].strip()
        role               = request.form["role"].strip()
        source             = request.form["source"]
        status             = request.form["status"]
        applied            = request.form.get("date_applied") or date.today().isoformat()
        url                = request.form.get("source_url", "").strip() or None
        notes              = request.form.get("notes", "").strip() or None
        follow_up_activity = request.form.get("follow_up_activity", "").strip() or None
        followed_up_date   = request.form.get("followed_up_date", "").strip() or None

        if not company or not role:
            flash("Company and role are required.", "danger")
            return redirect(url_for("add"))

        app_id, is_new = db.upsert_application(
            company=company, role=role, source=source,
            date_applied=applied, status=status,
            source_url=url, notes=notes,
            follow_up_activity=follow_up_activity,
            followed_up_date=followed_up_date,
        )
        tag = "Added" if is_new else "Updated"
        flash(f"{tag}: {company} — {role}", "success")
        return redirect(url_for("index"))

    return render_template("add.html", sources=SOURCES, today=date.today().isoformat())


@app.route("/application/<int:app_id>")
def detail(app_id):
    with db.get_conn() as conn:
        row = conn.execute("SELECT * FROM applications WHERE id=?", (app_id,)).fetchone()
        if row is None:
            flash("Application not found.", "danger")
            return redirect(url_for("index"))
        application = dict(row)
        history = [dict(h) for h in conn.execute(
            "SELECT * FROM status_history WHERE application_id=? ORDER BY changed_at DESC",
            (app_id,),
        ).fetchall()]
    return render_template("detail.html", app=application, history=history,
                           sources=SOURCES, today=date.today().isoformat())


@app.route("/application/<int:app_id>/update", methods=["POST"])
def update(app_id):
    new_status         = request.form["status"]
    new_company        = request.form.get("company", "").strip() or None
    new_role           = request.form.get("role", "").strip() or None
    notes              = request.form.get("notes", "").strip() or None
    change_date        = request.form.get("change_date", "").strip() or date.today().isoformat()
    source_url         = request.form.get("source_url", "").strip() or None
    follow_up_activity = request.form.get("follow_up_activity", "").strip() or None
    followed_up_date   = request.form.get("followed_up_date", "").strip() or None

    with db.get_conn() as conn:
        row = conn.execute("SELECT * FROM applications WHERE id=?", (app_id,)).fetchone()
        if row is None:
            flash("Application not found.", "danger")
            return redirect(url_for("index"))
        app_data = dict(row)

    # Log status change with the user-supplied date
    if app_data["status"] != new_status:
        db.upsert_application_status(
            app_id=app_id,
            new_status=new_status,
            source="manual",
            email_date=change_date,
            override_date=change_date,
        )

    # Update editable fields
    with db.get_conn() as conn:
        conn.execute(
            """UPDATE applications
               SET company=?, role=?, notes=?, source_url=?,
                   follow_up_activity=?, followed_up_date=?
               WHERE id=?""",
            (new_company or app_data["company"],
             new_role    or app_data["role"],
             notes, source_url,
             follow_up_activity, followed_up_date, app_id)
        )

    flash("Application updated.", "success")
    return redirect(url_for("detail", app_id=app_id))


@app.route("/application/<int:app_id>/delete", methods=["POST"])
def delete(app_id):
    with db.get_conn() as conn:
        conn.execute("DELETE FROM status_history WHERE application_id=?", (app_id,))
        conn.execute("DELETE FROM emails WHERE application_id=?", (app_id,))
        conn.execute("DELETE FROM applications WHERE id=?", (app_id,))
    flash("Application deleted.", "success")
    return redirect(url_for("index"))


@app.route("/recruiting")
def recruiting():
    priority_filter = request.args.get("status", "all")
    listings = db.get_saved_listings(priority=priority_filter if priority_filter != "all" else None)
    return render_template("recruiting.html", listings=listings, status_filter=priority_filter)


@app.route("/recruiting/add", methods=["POST"])
def recruiting_add():
    url      = request.form.get("url", "").strip()
    company  = request.form.get("company", "").strip() or None
    role     = request.form.get("role", "").strip() or None
    notes    = request.form.get("notes", "").strip() or None
    priority = request.form.get("priority", "medium")

    if not url:
        flash("URL is required.", "danger")
        return redirect(url_for("recruiting"))

    db.add_saved_listing(url=url, company=company, role=role, notes=notes, priority=priority)
    flash("Listing saved.", "success")
    return redirect(url_for("recruiting"))


@app.route("/recruiting/<int:listing_id>/status", methods=["POST"])
def recruiting_status(listing_id):
    status = request.form.get("status")
    db.update_saved_listing_status(listing_id, status)
    return redirect(url_for("recruiting"))


@app.route("/recruiting/<int:listing_id>/delete", methods=["POST"])
def recruiting_delete(listing_id):
    db.delete_saved_listing(listing_id)
    flash("Listing removed.", "success")
    return redirect(url_for("recruiting"))


if __name__ == "__main__":
    db.init_db()
    app.run(debug=True, port=5000)
