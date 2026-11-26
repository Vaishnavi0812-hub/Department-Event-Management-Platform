"""Department Event Management Platform - Flask + PostgreSQL."""
import csv
import hmac
import io
import os
import secrets
import threading
from datetime import date
from functools import wraps

import psycopg2
import psycopg2.extras
from flask import (Flask, Response, abort, flash, jsonify, redirect, render_template, request,
                   session, url_for)

app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY", "dev-secret-change-me")
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax")

# ---- Configuration (from ConfigMap / Secret env vars) ----
DEPT_NAME = os.getenv("DEPT_NAME", "Department of Computer Science")
EVENT_CATEGORIES = [c.strip() for c in os.getenv("EVENT_CATEGORIES", "Seminar,Workshop,Student Event").split(",") if c.strip()]
MAX_REGISTRATIONS = int(os.getenv("MAX_REGISTRATIONS", "50"))
REGISTRATION_OPEN = os.getenv("REGISTRATION_OPEN", "true").strip().lower() in ("1", "true", "yes", "on")
WELCOME_BANNER = os.getenv("WELCOME_BANNER", "Welcome to the Department Event Portal!")
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "changeme")

DB_CONFIG = {
    "host": os.getenv("DB_HOST", "localhost"),
    "port": int(os.getenv("DB_PORT", "5432")),
    "dbname": os.getenv("POSTGRES_DB", "eventsdb"),
    "user": os.getenv("POSTGRES_USER", "eventuser"),
    "password": os.getenv("POSTGRES_PASSWORD", "eventpass"),
    "connect_timeout": 5,
}

_schema_ready = False
_schema_lock = threading.Lock()

# Additive only: safe to run against a database created by the earlier version.
SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS events (
    id          SERIAL PRIMARY KEY,
    title       VARCHAR(200) NOT NULL,
    category    VARCHAR(100) NOT NULL,
    description TEXT,
    event_date  DATE NOT NULL,
    venue       VARCHAR(200),
    seat_limit  INTEGER NOT NULL CHECK (seat_limit > 0),
    created_at  TIMESTAMP DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS registrations (
    id            SERIAL PRIMARY KEY,
    event_id      INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    student_name  VARCHAR(150) NOT NULL,
    student_email VARCHAR(200) NOT NULL,
    registered_at TIMESTAMP DEFAULT NOW(),
    UNIQUE (event_id, student_email)
);
ALTER TABLE registrations ADD COLUMN IF NOT EXISTS cancel_code VARCHAR(16);
CREATE INDEX IF NOT EXISTS idx_registrations_email ON registrations (student_email);
"""


def get_conn():
    return psycopg2.connect(**DB_CONFIG)


def ensure_schema():
    """Create/upgrade tables once per process. An advisory lock stops replicas racing."""
    global _schema_ready
    if _schema_ready:
        return
    with _schema_lock:
        if _schema_ready:
            return
        conn = get_conn()
        try:
            with conn, conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_xact_lock(424242)")
                cur.execute(SCHEMA_SQL)
            _schema_ready = True
        finally:
            conn.close()


def db(sql, params=None, fetch="all"):
    """Run one statement in its own transaction. fetch: 'all', 'one', or None (returns rowcount)."""
    ensure_schema()
    conn = get_conn()
    try:
        with conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(sql, params)
            if fetch == "all":
                return cur.fetchall()
            if fetch == "one":
                return cur.fetchone()
            return cur.rowcount
    finally:
        conn.close()


EVENT_SELECT = """
SELECT e.*, COUNT(r.id) AS registered
FROM events e LEFT JOIN registrations r ON r.event_id = e.id
"""


def list_events(q="", category="", when="upcoming"):
    where, params = [], []
    if q:
        like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        where.append("(e.title ILIKE %s OR e.description ILIKE %s OR e.venue ILIKE %s)")
        params += [like, like, like]
    if category:
        where.append("e.category = %s")
        params.append(category)
    if when == "upcoming":
        where.append("e.event_date >= CURRENT_DATE")
    elif when == "past":
        where.append("e.event_date < CURRENT_DATE")
    order = "e.event_date DESC, e.id DESC" if when == "past" else "e.event_date, e.id"
    sql = EVENT_SELECT + (" WHERE " + " AND ".join(where) if where else "") + f" GROUP BY e.id ORDER BY {order}"
    return db(sql, params)


def get_event(event_id):
    return db(EVENT_SELECT + " WHERE e.id = %s GROUP BY e.id", (event_id,), fetch="one")


# ---- Auth & CSRF ----
def is_admin():
    return session.get("admin") is True


def admin_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if not is_admin():
            flash("Please log in as admin to do that.", "warning")
            return redirect(url_for("login", next=request.path))
        return view(*args, **kwargs)
    return wrapper


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_hex(16)
    return session["csrf"]


@app.before_request
def check_csrf():
    # HTML forms carry a per-session token; the JSON API is public and cookie-less by design.
    if request.method == "POST" and not request.path.startswith("/api/"):
        sent = request.form.get("csrf_token", "")
        if not sent or not hmac.compare_digest(sent, session.get("csrf", "")):
            abort(400, "Invalid or missing form token. Reload the page and try again.")


@app.context_processor
def inject_globals():
    return {"dept": DEPT_NAME, "banner": WELCOME_BANNER, "reg_open": REGISTRATION_OPEN,
            "host": os.getenv("HOSTNAME", "local"), "is_admin": is_admin(), "csrf_token": csrf_token,
            "categories": EVENT_CATEGORIES, "max_reg": MAX_REGISTRATIONS, "today": date.today()}


def safe_next(target):
    return target if target and target.startswith("/") and not target.startswith("//") else url_for("index")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        user_ok = hmac.compare_digest(request.form.get("username", ""), ADMIN_USERNAME)
        pass_ok = hmac.compare_digest(request.form.get("password", ""), ADMIN_PASSWORD)
        if user_ok and pass_ok:
            session.clear()
            session["admin"] = True
            flash("Logged in as admin.", "success")
            return redirect(safe_next(request.form.get("next")))
        flash("Wrong username or password.", "danger")
    return render_template("login.html", next=request.args.get("next", ""))


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    flash("Logged out.", "info")
    return redirect(url_for("index"))


# ---- Events ----
@app.route("/")
def index():
    q = request.args.get("q", "").strip()
    category = request.args.get("category", "").strip()
    when = request.args.get("when", "upcoming")
    if when not in ("upcoming", "past", "all"):
        when = "upcoming"
    events = list_events(q, category, when)
    return render_template("index.html", events=events, q=q, category=category, when=when,
                           filtered=bool(q or category or when != "upcoming"))


@app.route("/events/<int:event_id>")
def event_detail(event_id):
    event = get_event(event_id)
    if not event:
        abort(404)
    regs = []
    if is_admin():
        regs = db("SELECT id, student_name, student_email, registered_at FROM registrations "
                  "WHERE event_id = %s ORDER BY registered_at, id", (event_id,))
    return render_template("event_detail.html", e=event, regs=regs)


def parse_event_form(form, current_category=None):
    """Returns (values, error)."""
    title = form.get("title", "").strip()
    if not title:
        return None, "Title is required."
    try:
        event_date = date.fromisoformat(form.get("event_date", ""))
    except ValueError:
        return None, "Please enter a valid date."
    try:
        seat_limit = int(form.get("seat_limit", MAX_REGISTRATIONS))
    except ValueError:
        return None, "Seat limit must be a number."
    if not 1 <= seat_limit <= MAX_REGISTRATIONS:
        return None, f"Seat limit must be between 1 and {MAX_REGISTRATIONS}."
    category = form.get("category", "")
    if category not in EVENT_CATEGORIES and category != current_category:
        category = EVENT_CATEGORIES[0]
    return {"title": title[:200], "category": category, "description": form.get("description", "").strip(),
            "event_date": event_date, "venue": form.get("venue", "").strip()[:200], "seat_limit": seat_limit}, None


@app.route("/events/add", methods=["GET", "POST"])
@admin_required
def add_event():
    if request.method == "POST":
        values, error = parse_event_form(request.form)
        if error:
            flash(error, "danger")
            return render_template("event_form.html", e=request.form, editing=False)
        row = db("INSERT INTO events (title, category, description, event_date, venue, seat_limit) "
                 "VALUES (%(title)s, %(category)s, %(description)s, %(event_date)s, %(venue)s, %(seat_limit)s) "
                 "RETURNING id", values, fetch="one")
        flash(f"Event '{values['title']}' created.", "success")
        return redirect(url_for("event_detail", event_id=row["id"]))
    return render_template("event_form.html", e={"seat_limit": MAX_REGISTRATIONS}, editing=False)


@app.route("/events/<int:event_id>/edit", methods=["GET", "POST"])
@admin_required
def edit_event(event_id):
    event = get_event(event_id)
    if not event:
        abort(404)
    if request.method == "POST":
        values, error = parse_event_form(request.form, current_category=event["category"])
        if not error and values["seat_limit"] < event["registered"]:
            error = f"{event['registered']} students are already registered; the seat limit can't go below that."
        if error:
            flash(error, "danger")
            return render_template("event_form.html", e={**request.form, "id": event_id,
                                   "category_extra": event["category"]}, editing=True)
        values["id"] = event_id
        db("UPDATE events SET title=%(title)s, category=%(category)s, description=%(description)s, "
           "event_date=%(event_date)s, venue=%(venue)s, seat_limit=%(seat_limit)s WHERE id=%(id)s", values, fetch=None)
        flash("Event updated.", "success")
        return redirect(url_for("event_detail", event_id=event_id))
    return render_template("event_form.html", e={**event, "category_extra": event["category"]}, editing=True)


@app.route("/events/<int:event_id>/delete", methods=["POST"])
@admin_required
def delete_event(event_id):
    row = db("DELETE FROM events WHERE id = %s RETURNING title", (event_id,), fetch="one")
    flash(f"Deleted '{row['title']}' and its registrations." if row else "Event not found.",
          "success" if row else "warning")
    return redirect(url_for("index"))


@app.route("/events/<int:event_id>/registrations/<int:reg_id>/delete", methods=["POST"])
@admin_required
def remove_registration(event_id, reg_id):
    n = db("DELETE FROM registrations WHERE id = %s AND event_id = %s", (reg_id, event_id), fetch=None)
    flash("Registration removed." if n else "Registration not found.", "success" if n else "warning")
    return redirect(url_for("event_detail", event_id=event_id))


def csv_safe(value):
    """Stop spreadsheet apps from treating user input as a formula."""
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@") else text


@app.route("/events/<int:event_id>/registrations.csv")
@admin_required
def export_registrations(event_id):
    event = get_event(event_id)
    if not event:
        abort(404)
    regs = db("SELECT student_name, student_email, registered_at FROM registrations "
              "WHERE event_id = %s ORDER BY registered_at, id", (event_id,))
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Name", "Email", "Registered at"])
    for r in regs:
        writer.writerow([csv_safe(r["student_name"]), csv_safe(r["student_email"]),
                         r["registered_at"].strftime("%Y-%m-%d %H:%M")])
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=event-{event_id}-registrations.csv"})


# ---- Registration ----
def do_register(event_id, name, email):
    """Returns (ok, message, cancel_code). Row lock on the event enforces the seat limit under concurrency."""
    if not REGISTRATION_OPEN:
        return False, "Registration is currently closed.", None
    if not name or not email or "@" not in email:
        return False, "Name and a valid email are required.", None
    ensure_schema()
    conn = get_conn()
    try:
        with conn, conn.cursor() as cur:
            cur.execute("SELECT title, seat_limit, event_date FROM events WHERE id=%s FOR UPDATE", (event_id,))
            row = cur.fetchone()
            if not row:
                return False, "Event not found.", None
            title, seat_limit, event_date = row
            if event_date < date.today():
                return False, f"'{title}' has already taken place.", None
            cur.execute("SELECT COUNT(*) FROM registrations WHERE event_id=%s", (event_id,))
            if cur.fetchone()[0] >= seat_limit:
                return False, f"Sorry, '{title}' is full.", None
            code = secrets.token_hex(4).upper()
            cur.execute("INSERT INTO registrations (event_id, student_name, student_email, cancel_code) "
                        "VALUES (%s,%s,%s,%s) ON CONFLICT (event_id, student_email) DO NOTHING",
                        (event_id, name[:150], email[:200], code))
            if cur.rowcount == 0:
                return False, f"{email} is already registered for '{title}'.", None
            return True, f"{name} registered for '{title}'.", code
    finally:
        conn.close()


def do_cancel(email, code):
    """Returns (ok, message)."""
    if not email or not code:
        return False, "Email and cancellation code are required."
    row = db("DELETE FROM registrations r USING events e WHERE r.event_id = e.id "
             "AND r.student_email = %s AND r.cancel_code = %s RETURNING e.title",
             (email, code.upper()), fetch="one")
    if not row:
        return False, "No registration matches that email and code."
    return True, f"Your registration for '{row['title']}' has been cancelled."


@app.route("/events/<int:event_id>/register", methods=["POST"])
def register(event_id):
    ok, msg, code = do_register(event_id, request.form.get("name", "").strip(),
                                request.form.get("email", "").strip().lower())
    if ok:
        flash(f"{msg} Your cancellation code is {code}. Keep it if you might need to cancel.", "success")
    else:
        flash(msg, "danger")
    return redirect(safe_next(request.form.get("next")))


@app.route("/cancel", methods=["GET", "POST"])
def cancel():
    if request.method == "POST":
        ok, msg = do_cancel(request.form.get("email", "").strip().lower(), request.form.get("code", "").strip())
        flash(msg, "success" if ok else "danger")
        if ok:
            return redirect(url_for("index"))
    return render_template("cancel.html", email=request.form.get("email", ""))


# ---- JSON API ----
def event_json(r):
    r = dict(r)
    r["event_date"] = r["event_date"].isoformat()
    r["created_at"] = r["created_at"].isoformat() if r.get("created_at") else None
    r["seats_left"] = max(0, r["seat_limit"] - r["registered"])
    return r


@app.route("/api/events")
def api_events():
    when = request.args.get("when", "all")
    rows = list_events(request.args.get("q", "").strip(), request.args.get("category", "").strip(),
                       when if when in ("upcoming", "past", "all") else "all")
    return jsonify([event_json(r) for r in rows])


@app.route("/api/events/<int:event_id>")
def api_event(event_id):
    event = get_event(event_id)
    if not event:
        return jsonify({"error": "not found"}), 404
    return jsonify(event_json(event))


@app.route("/api/events/<int:event_id>/register", methods=["POST"])
def api_register(event_id):
    data = request.get_json(silent=True) or {}
    ok, msg, code = do_register(event_id, str(data.get("name", "")).strip(), str(data.get("email", "")).strip().lower())
    body = {"ok": ok, "message": msg}
    if ok:
        body["cancel_code"] = code
    return jsonify(body), (201 if ok else 409)


@app.route("/api/registrations/cancel", methods=["POST"])
def api_cancel():
    data = request.get_json(silent=True) or {}
    ok, msg = do_cancel(str(data.get("email", "")).strip().lower(), str(data.get("code", "")).strip())
    return jsonify({"ok": ok, "message": msg}), (200 if ok else 404)


@app.route("/api/config")
def api_config():
    return jsonify({"DEPT_NAME": DEPT_NAME, "EVENT_CATEGORIES": EVENT_CATEGORIES,
                    "MAX_REGISTRATIONS": MAX_REGISTRATIONS, "REGISTRATION_OPEN": REGISTRATION_OPEN,
                    "WELCOME_BANNER": WELCOME_BANNER})


@app.route("/health")
def health():
    try:
        ensure_schema()
        conn = get_conn()
        conn.close()
        return jsonify({"status": "ok", "db": "up"}), 200
    except Exception as exc:  # noqa: BLE001
        return jsonify({"status": "error", "db": str(exc)}), 503


@app.errorhandler(400)
@app.errorhandler(404)
def http_error(err):
    if request.path.startswith("/api/"):
        return jsonify({"error": err.description}), err.code
    return render_template("error.html", code=err.code, message=err.description), err.code


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False)
