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

STATUSES = ["applied", "screening", "interview", "offer", "rejected", "withdrawn", "network conversation"]
SOURCES  = ["linkedin", "indeed", "email", "manual"]

STATUS_COLORS = {
    "applied":              "primary",
    "screening":            "info",
    "interview":            "warning",
    "offer":                "success",
    "rejected":             "danger",
    "withdrawn":            "secondary",
    "network conversation": "dark",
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
    group_by_week = request.args.get("view") == "week"

    apps = db.get_all_applications()

    if status_filter:
        apps = [a for a in apps if a["status"] == status_filter]
    if search:
        q = search.lower()
        apps = [a for a in apps if q in a["company"].lower() or q in a["role"].lower()]

    counts = db.get_status_counts()

    weeks = None
    if group_by_week:
        apps_sorted = sorted(apps, key=lambda a: _week_sort_key(a["date_applied"]), reverse=True)
        weeks = []
        for key, group in groupby(apps_sorted, key=lambda a: _week_label(a["date_applied"])):
            weeks.append((key, list(group)))

    return render_template("index.html", apps=apps, counts=counts,
                           status_filter=status_filter, search=search,
                           group_by_week=group_by_week, weeks=weeks)


@app.route("/add", methods=["GET", "POST"])
def add():
    if request.method == "POST":
        company  = request.form["company"].strip()
        role     = request.form["role"].strip()
        source   = request.form["source"]
        status   = request.form["status"]
        applied  = request.form.get("date_applied") or date.today().isoformat()
        url      = request.form.get("source_url", "").strip() or None
        notes    = request.form.get("notes", "").strip() or None

        if not company or not role:
            flash("Company and role are required.", "danger")
            return redirect(url_for("add"))

        app_id, is_new = db.upsert_application(
            company=company, role=role, source=source,
            date_applied=applied, status=status,
            source_url=url, notes=notes,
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
    return render_template("detail.html", app=application, history=history, sources=SOURCES)


@app.route("/application/<int:app_id>/update", methods=["POST"])
def update(app_id):
    new_status = request.form["status"]
    notes      = request.form.get("notes", "").strip() or None

    with db.get_conn() as conn:
        row = conn.execute("SELECT * FROM applications WHERE id=?", (app_id,)).fetchone()
        if row is None:
            flash("Application not found.", "danger")
            return redirect(url_for("index"))
        app_data = dict(row)

    db.upsert_application(
        company=app_data["company"], role=app_data["role"],
        source=app_data["source"], date_applied=app_data["date_applied"],
        status=new_status,
        source_url=app_data["source_url"],
        notes=notes if notes is not None else app_data["notes"],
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


if __name__ == "__main__":
    db.init_db()
    app.run(debug=True, port=5000)
