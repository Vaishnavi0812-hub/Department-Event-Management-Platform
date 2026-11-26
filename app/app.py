"""Department Event Management Platform - Flask + PostgreSQL."""
import calendar
import csv
import hmac
import io
import os
import re
import secrets
import threading
from datetime import date, datetime, time, timedelta, timezone
from functools import wraps

import psycopg2
import psycopg2.extras
from flask import (Flask, Response, abort, flash, jsonify, redirect, render_template, request,
                   session, url_for)

app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY", "dev-secret-change-me")
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  MAX_CONTENT_LENGTH=4 * 1024 * 1024)  # request cap; posters themselves are capped below

POSTER_MAX_BYTES = 2 * 1024 * 1024
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
MY_REGS_LIMIT = 50  # registrations remembered per browser session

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
ALTER TABLE events ADD COLUMN IF NOT EXISTS start_time   TIME;
ALTER TABLE events ADD COLUMN IF NOT EXISTS end_time     TIME;
ALTER TABLE events ADD COLUMN IF NOT EXISTS organizer    VARCHAR(200);
ALTER TABLE events ADD COLUMN IF NOT EXISTS speaker      VARCHAR(200);
ALTER TABLE events ADD COLUMN IF NOT EXISTS reg_deadline DATE;
ALTER TABLE registrations ADD COLUMN IF NOT EXISTS status VARCHAR(12) NOT NULL DEFAULT 'confirmed';
ALTER TABLE registrations ADD COLUMN IF NOT EXISTS checked_in_at TIMESTAMP;
CREATE TABLE IF NOT EXISTS event_posters (
    event_id   INTEGER PRIMARY KEY REFERENCES events(id) ON DELETE CASCADE,
    mime       VARCHAR(40) NOT NULL,
    data       BYTEA NOT NULL,
    updated_at TIMESTAMP NOT NULL DEFAULT NOW()
);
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


class tx:
    """`with tx() as cur:` one transaction spanning several statements (RealDictCursor)."""
    def __enter__(self):
        ensure_schema()
        self.conn = get_conn()
        self.conn.__enter__()
        self.cur = self.conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        return self.cur

    def __exit__(self, *exc):
        try:
            self.cur.close()
            self.conn.__exit__(*exc)   # commit, or roll back on exception
        finally:
            self.conn.close()
        return False


# `registered` counts confirmed seats only; waitlisted students don't take a seat.
EVENT_SELECT = """
SELECT e.*,
       COUNT(r.id) FILTER (WHERE r.status = 'confirmed')  AS registered,
       COUNT(r.id) FILTER (WHERE r.status = 'waitlisted') AS waitlisted,
       COUNT(r.checked_in_at)                             AS attended,
       (SELECT p.updated_at FROM event_posters p WHERE p.event_id = e.id) AS poster_at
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


def reg_state(e):
    """Why someone can or can't register: past | closed | deadline | waitlist | open."""
    today = date.today()
    if e["event_date"] < today:
        return "past"
    if not REGISTRATION_OPEN:
        return "closed"
    if e.get("reg_deadline") and today > e["reg_deadline"]:
        return "deadline"
    if e["registered"] >= e["seat_limit"]:
        return "waitlist"
    return "open"


def fmt_time_range(e):
    if not e.get("start_time"):
        return ""
    s = e["start_time"].strftime("%H:%M")
    return f"{s} – {e['end_time'].strftime('%H:%M')}" if e.get("end_time") else s


def my_reg_ids():
    return session.get("my_regs", [])


def remember_reg(reg_id):
    """Registrations this browser has proven it owns (registered here, or entered the code)."""
    ids = [i for i in my_reg_ids() if i != reg_id]
    session["my_regs"] = ([reg_id] + ids)[:MY_REGS_LIMIT]


@app.context_processor
def inject_globals():
    return {"dept": DEPT_NAME, "banner": WELCOME_BANNER, "reg_open": REGISTRATION_OPEN,
            "host": os.getenv("HOSTNAME", "local"), "is_admin": is_admin(), "csrf_token": csrf_token,
            "categories": EVENT_CATEGORIES, "max_reg": MAX_REGISTRATIONS, "today": date.today(),
            "reg_state": reg_state, "time_range": fmt_time_range, "my_count": len(my_reg_ids())}


def safe_next(target):
    return target if target and target.startswith("/") and not target.startswith("//") else url_for("index")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        user_ok = hmac.compare_digest(request.form.get("username", ""), ADMIN_USERNAME)
        pass_ok = hmac.compare_digest(request.form.get("password", ""), ADMIN_PASSWORD)
        if user_ok and pass_ok:
            keep = my_reg_ids()
            session.clear()
            session["admin"] = True
            if keep:
                session["my_regs"] = keep
            flash("Logged in as admin.", "success")
            return redirect(safe_next(request.form.get("next")))
        flash("Wrong username or password.", "danger")
    return render_template("login.html", next=request.args.get("next", ""))


@app.route("/logout", methods=["POST"])
def logout():
    keep = my_reg_ids()
    session.clear()
    if keep:
        session["my_regs"] = keep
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
    filtered = bool(q or category or when != "upcoming")
    past_count = 0
    if not events and not filtered:
        past_count = db("SELECT COUNT(*) AS n FROM events WHERE event_date < CURRENT_DATE", fetch="one")["n"]
    return render_template("index.html", events=events, q=q, category=category, when=when,
                           filtered=filtered, past_count=past_count)


REG_COLUMNS = """id, student_name, student_email, registered_at, status, checked_in_at,
       CASE WHEN status = 'waitlisted' THEN
            ROW_NUMBER() OVER (PARTITION BY event_id, status ORDER BY registered_at, id) END AS waitlist_pos"""


@app.route("/events/<int:event_id>")
def event_detail(event_id):
    event = get_event(event_id)
    if not event:
        abort(404)
    regs = []
    if is_admin():
        regs = db(f"SELECT {REG_COLUMNS} FROM registrations WHERE event_id = %s "
                  "ORDER BY status = 'waitlisted', registered_at, id", (event_id,))
    return render_template("event_detail.html", e=event, regs=regs, state=reg_state(event))


@app.route("/events/<int:event_id>/poster")
def event_poster(event_id):
    row = db("SELECT mime, data FROM event_posters WHERE event_id = %s", (event_id,), fetch="one")
    if not row:
        abort(404)
    # URLs carry ?v=<updated_at>, so a long cache is safe; nosniff stops content-type guessing.
    return Response(bytes(row["data"]), mimetype=row["mime"],
                    headers={"Cache-Control": "public, max-age=86400", "X-Content-Type-Options": "nosniff"})


def _opt_time(raw, label):
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        return time.fromisoformat(raw).replace(second=0, microsecond=0)
    except ValueError:
        raise ValueError(f"Please enter a valid {label}.")


def parse_event_form(form, current=None):
    """Returns (values, error). `current` is the stored event when editing."""
    title = form.get("title", "").strip()
    if not title:
        return None, "Title is required."
    try:
        event_date = date.fromisoformat(form.get("event_date", ""))
    except ValueError:
        return None, "Please enter a valid date."
    # New events can't be in the past; an existing event may keep (or fix) its date.
    if event_date < date.today() and (current is None or event_date != current["event_date"]):
        return None, "The event date can't be in the past."
    try:
        start_time = _opt_time(form.get("start_time"), "start time")
        end_time = _opt_time(form.get("end_time"), "end time")
    except ValueError as exc:
        return None, str(exc)
    if end_time and not start_time:
        return None, "Add a start time, or leave the end time empty."
    if start_time and end_time and end_time <= start_time:
        return None, "The end time must be after the start time."
    reg_deadline = None
    if form.get("reg_deadline", "").strip():
        try:
            reg_deadline = date.fromisoformat(form.get("reg_deadline"))
        except ValueError:
            return None, "Please enter a valid registration deadline."
        if reg_deadline > event_date:
            return None, "The registration deadline can't be after the event date."
    try:
        seat_limit = int(form.get("seat_limit", MAX_REGISTRATIONS))
    except ValueError:
        return None, "Seat limit must be a number."
    if not 1 <= seat_limit <= MAX_REGISTRATIONS:
        return None, f"Seat limit must be between 1 and {MAX_REGISTRATIONS}."
    category = form.get("category", "")
    if category not in EVENT_CATEGORIES and category != (current or {}).get("category"):
        category = EVENT_CATEGORIES[0]
    return {"title": title[:200], "category": category, "description": form.get("description", "").strip(),
            "event_date": event_date, "venue": form.get("venue", "").strip()[:200], "seat_limit": seat_limit,
            "start_time": start_time, "end_time": end_time, "reg_deadline": reg_deadline,
            "organizer": form.get("organizer", "").strip()[:200] or None,
            "speaker": form.get("speaker", "").strip()[:200] or None}, None


IMAGE_SIGNATURES = [(b"\x89PNG\r\n\x1a\n", "image/png"), (b"\xff\xd8\xff", "image/jpeg"),
                    (b"GIF87a", "image/gif"), (b"GIF89a", "image/gif")]


def read_poster(files):
    """Returns (mime, data, error); (None, None, None) when no file was chosen."""
    f = files.get("poster")
    if not f or not f.filename:
        return None, None, None
    data = f.read(POSTER_MAX_BYTES + 1)
    if len(data) > POSTER_MAX_BYTES:
        return None, None, "The poster must be 2 MB or smaller."
    # Trust the file's bytes, not its name or the browser-sent content type.
    for sig, mime in IMAGE_SIGNATURES:
        if data.startswith(sig):
            return mime, data, None
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", data, None
    return None, None, "The poster must be a PNG, JPEG, GIF or WebP image."


def save_poster(cur, event_id, mime, data):
    cur.execute("INSERT INTO event_posters (event_id, mime, data) VALUES (%s, %s, %s) "
                "ON CONFLICT (event_id) DO UPDATE SET mime = EXCLUDED.mime, data = EXCLUDED.data, "
                "updated_at = NOW()", (event_id, mime, psycopg2.Binary(data)))


def promote_waitlist(cur, event_id):
    """Fill free seats from the waitlist, oldest first. Caller must hold the event row lock."""
    cur.execute("SELECT seat_limit - (SELECT COUNT(*) FROM registrations "
                "WHERE event_id = %s AND status = 'confirmed') AS free FROM events WHERE id = %s",
                (event_id, event_id))
    row = cur.fetchone()
    free = row["free"] if row else 0
    if free <= 0:
        return []
    cur.execute("UPDATE registrations SET status = 'confirmed' WHERE id IN ("
                " SELECT id FROM registrations WHERE event_id = %s AND status = 'waitlisted'"
                " ORDER BY registered_at, id LIMIT %s) RETURNING student_name", (event_id, free))
    return [r["student_name"] for r in cur.fetchall()]


def promoted_note(names):
    if not names:
        return ""
    return f" Moved from the waitlist into a seat: {', '.join(names)}."


def form_values(event):
    """Stored event -> values the edit form shows (HH:MM times, ISO dates)."""
    e = dict(event)
    for k in ("start_time", "end_time"):
        e[k] = e[k].strftime("%H:%M") if e.get(k) else ""
    return e


EVENT_FIELDS = ("title", "category", "description", "event_date", "venue", "seat_limit",
                "start_time", "end_time", "reg_deadline", "organizer", "speaker")


@app.route("/events/add", methods=["GET", "POST"])
@admin_required
def add_event():
    if request.method == "POST":
        values, error = parse_event_form(request.form)
        mime, data, poster_error = read_poster(request.files)
        error = error or poster_error
        if error:
            flash(error, "danger")
            return render_template("event_form.html", e=request.form, editing=False)
        cols = ", ".join(EVENT_FIELDS)
        params = ", ".join(f"%({f})s" for f in EVENT_FIELDS)
        with tx() as cur:
            cur.execute(f"INSERT INTO events ({cols}) VALUES ({params}) RETURNING id", values)
            event_id = cur.fetchone()["id"]
            if data:
                save_poster(cur, event_id, mime, data)
        flash(f"Event '{values['title']}' created.", "success")
        return redirect(url_for("event_detail", event_id=event_id))
    return render_template("event_form.html", e={"seat_limit": MAX_REGISTRATIONS}, editing=False)


@app.route("/events/<int:event_id>/edit", methods=["GET", "POST"])
@admin_required
def edit_event(event_id):
    event = get_event(event_id)
    if not event:
        abort(404)
    if request.method == "POST":
        values, error = parse_event_form(request.form, current=event)
        mime, data, poster_error = read_poster(request.files)
        error = error or poster_error
        if not error and values["seat_limit"] < event["registered"]:
            error = f"{event['registered']} students already have a seat; the seat limit can't go below that."
        if error:
            flash(error, "danger")
            return render_template("event_form.html", e={**request.form, "id": event_id,
                                   "poster_at": event["poster_at"], "category_extra": event["category"]},
                                   editing=True)
        values["id"] = event_id
        sets = ", ".join(f"{f} = %({f})s" for f in EVENT_FIELDS)
        with tx() as cur:
            cur.execute("SELECT 1 FROM events WHERE id = %s FOR UPDATE", (event_id,))
            cur.execute(f"UPDATE events SET {sets} WHERE id = %(id)s", values)
            if data:
                save_poster(cur, event_id, mime, data)
            elif request.form.get("remove_poster"):
                cur.execute("DELETE FROM event_posters WHERE event_id = %s", (event_id,))
            promoted = promote_waitlist(cur, event_id)   # a higher seat limit frees seats
        flash("Event updated." + promoted_note(promoted), "success")
        return redirect(url_for("event_detail", event_id=event_id))
    return render_template("event_form.html", e={**form_values(event), "category_extra": event["category"]},
                           editing=True)


@app.route("/events/<int:event_id>/delete", methods=["POST"])
@admin_required
def delete_event(event_id):
    row = db("DELETE FROM events WHERE id = %s RETURNING title", (event_id,), fetch="one")
    flash(f"Deleted '{row['title']}' and its registrations." if row else "Event not found.",
          "success" if row else "warning")
    return redirect(url_for("index"))


def cancel_registration(match_sql, params):
    """Delete the one registration matching `match_sql` (on alias r) and fill the freed seat.
    Returns (event_title, promoted_names), or None if nothing matched."""
    with tx() as cur:
        cur.execute(f"SELECT r.id, r.event_id FROM registrations r WHERE {match_sql} LIMIT 1", params)
        reg = cur.fetchone()
        if not reg:
            return None
        # Same lock order as registering (event row first), so seat counts can't race.
        cur.execute("SELECT title FROM events WHERE id = %s FOR UPDATE", (reg["event_id"],))
        title = cur.fetchone()["title"]
        cur.execute("DELETE FROM registrations WHERE id = %s", (reg["id"],))
        if cur.rowcount == 0:
            return None
        return title, promote_waitlist(cur, reg["event_id"])


@app.route("/events/<int:event_id>/registrations/<int:reg_id>/delete", methods=["POST"])
@admin_required
def remove_registration(event_id, reg_id):
    result = cancel_registration("r.id = %s AND r.event_id = %s", (reg_id, event_id))
    if result:
        flash("Registration removed." + promoted_note(result[1]), "success")
    else:
        flash("Registration not found.", "warning")
    return redirect(url_for("event_detail", event_id=event_id))


@app.route("/events/<int:event_id>/registrations/<int:reg_id>/checkin", methods=["POST"])
@admin_required
def toggle_checkin(event_id, reg_id):
    row = db("UPDATE registrations SET checked_in_at = CASE WHEN checked_in_at IS NULL THEN NOW() END "
             "WHERE id = %s AND event_id = %s AND status = 'confirmed' "
             "RETURNING student_name, checked_in_at", (reg_id, event_id), fetch="one")
    if not row:
        flash("Only students with a confirmed seat can be checked in.", "warning")
    elif row["checked_in_at"]:
        flash(f"{row['student_name']} checked in.", "success")
    else:
        flash(f"Check-in undone for {row['student_name']}.", "info")
    return redirect(url_for("event_detail", event_id=event_id) + "#registrations")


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
    regs = db(f"SELECT {REG_COLUMNS} FROM registrations WHERE event_id = %s "
              "ORDER BY status = 'waitlisted', registered_at, id", (event_id,))
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Name", "Email", "Status", "Waitlist position", "Registered at", "Checked in at"])
    for r in regs:
        writer.writerow([csv_safe(r["student_name"]), csv_safe(r["student_email"]), r["status"],
                         r["waitlist_pos"] or "", r["registered_at"].strftime("%Y-%m-%d %H:%M"),
                         r["checked_in_at"].strftime("%Y-%m-%d %H:%M") if r["checked_in_at"] else ""])
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=event-{event_id}-registrations.csv"})


# ---- Registration ----
def do_register(event_id, name, email):
    """Returns a dict: ok, message, and on success cancel_code, status, reg_id (+ waitlist_position).
    The event row lock enforces the seat limit under concurrency; a full event puts people on the waitlist."""
    def fail(message):
        return {"ok": False, "message": message}

    if not REGISTRATION_OPEN:
        return fail("Registration is currently closed.")
    if not name or not EMAIL_RE.match(email or ""):
        return fail("Name and a valid email are required.")
    with tx() as cur:
        cur.execute("SELECT title, seat_limit, event_date, reg_deadline FROM events WHERE id=%s FOR UPDATE",
                    (event_id,))
        ev = cur.fetchone()
        if not ev:
            return fail("Event not found.")
        today = date.today()
        if ev["event_date"] < today:
            return fail(f"'{ev['title']}' has already taken place.")
        if ev["reg_deadline"] and today > ev["reg_deadline"]:
            return fail(f"Registration for '{ev['title']}' closed on {ev['reg_deadline']:%d %b %Y}.")
        cur.execute("SELECT COUNT(*) AS n FROM registrations WHERE event_id=%s AND status='confirmed'", (event_id,))
        status = "confirmed" if cur.fetchone()["n"] < ev["seat_limit"] else "waitlisted"
        code = secrets.token_hex(4).upper()
        cur.execute("INSERT INTO registrations (event_id, student_name, student_email, cancel_code, status) "
                    "VALUES (%s,%s,%s,%s,%s) ON CONFLICT (event_id, student_email) DO NOTHING RETURNING id",
                    (event_id, name[:150], email[:200], code, status))
        row = cur.fetchone()
        if not row:
            return fail(f"{email} is already registered for '{ev['title']}'.")
        result = {"ok": True, "cancel_code": code, "status": status, "reg_id": row["id"]}
        if status == "confirmed":
            result["message"] = f"{name} registered for '{ev['title']}'."
        else:
            cur.execute("SELECT COUNT(*) AS n FROM registrations WHERE event_id=%s AND status='waitlisted' "
                        "AND id <= %s", (event_id, row["id"]))
            result["waitlist_position"] = cur.fetchone()["n"]
            result["message"] = (f"'{ev['title']}' is full, so {name} is #{result['waitlist_position']} on the "
                                 "waitlist and will get a seat automatically if one frees up.")
        return result


def do_cancel(email, code):
    """Returns (ok, message)."""
    if not email or not code:
        return False, "Email and cancellation code are required."
    result = cancel_registration("r.student_email = %s AND r.cancel_code = %s", (email, code.upper()))
    if not result:
        return False, "No registration matches that email and code."
    return True, f"Your registration for '{result[0]}' has been cancelled."


@app.route("/events/<int:event_id>/register", methods=["POST"])
def register(event_id):
    res = do_register(event_id, request.form.get("name", "").strip(),
                      request.form.get("email", "").strip().lower())
    if res["ok"]:
        remember_reg(res["reg_id"])
        flash(f"{res['message']} Your cancellation code is {res['cancel_code']}. It's also saved under "
              "'My registrations' in this browser.", "success" if res["status"] == "confirmed" else "info")
    else:
        flash(res["message"], "danger")
    return redirect(safe_next(request.form.get("next")))


@app.route("/my-registrations", methods=["GET", "POST"])
def my_registrations():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        code = request.form.get("code", "").strip().upper()
        row = db("SELECT id FROM registrations WHERE student_email = %s AND cancel_code = %s",
                 (email, code), fetch="one") if email and code else None
        if row:
            remember_reg(row["id"])
            flash("Registration added to this list.", "success")
            return redirect(url_for("my_registrations"))
        flash("No registration matches that email and code.", "danger")
    ids = my_reg_ids()
    regs = []
    if ids:
        regs = db(f"SELECT r.*, e.title, e.event_date, e.start_time, e.end_time, e.venue, e.category FROM ("
                  f" SELECT {REG_COLUMNS}, event_id, cancel_code FROM registrations) r "
                  "JOIN events e ON e.id = r.event_id WHERE r.id = ANY(%s) "
                  "ORDER BY e.event_date < CURRENT_DATE, e.event_date, e.start_time NULLS FIRST", (ids,))
        found = {r["id"] for r in regs}
        if len(found) != len(ids):   # forget registrations that were cancelled or deleted elsewhere
            session["my_regs"] = [i for i in ids if i in found]
    return render_template("my_registrations.html", regs=regs, email=request.form.get("email", ""))


@app.route("/my-registrations/<int:reg_id>/cancel", methods=["POST"])
def my_registration_cancel(reg_id):
    if reg_id not in my_reg_ids():
        abort(404)
    result = cancel_registration("r.id = %s", (reg_id,))
    session["my_regs"] = [i for i in my_reg_ids() if i != reg_id]
    flash(f"Your registration for '{result[0]}' has been cancelled." if result else "That registration no longer exists.",
          "success" if result else "warning")
    return redirect(url_for("my_registrations"))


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
    for k in ("event_date", "created_at", "reg_deadline"):
        r[k] = r[k].isoformat() if r.get(k) else None
    for k in ("start_time", "end_time"):
        r[k] = r[k].strftime("%H:%M") if r.get(k) else None
    poster_at = r.pop("poster_at", None)
    r["poster_url"] = (url_for("event_poster", event_id=r["id"], v=int(poster_at.timestamp()))
                       if poster_at else None)
    r["seats_left"] = max(0, r["seat_limit"] - r["registered"])
    r["registration"] = reg_state(dict(r, event_date=date.fromisoformat(r["event_date"]),
                                       reg_deadline=date.fromisoformat(r["reg_deadline"]) if r["reg_deadline"] else None))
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
    res = do_register(event_id, str(data.get("name", "")).strip(), str(data.get("email", "")).strip().lower())
    res.pop("reg_id", None)
    return jsonify(res), (201 if res["ok"] else 409)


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


# ---- Calendar & .ics ----
def parse_month(raw):
    try:
        y, m = (int(x) for x in (raw or "").split("-"))
        return date(y, m, 1)
    except ValueError:
        return date.today().replace(day=1)


@app.route("/calendar")
def calendar_view():
    first = parse_month(request.args.get("month"))
    weeks = calendar.Calendar(firstweekday=0).monthdatescalendar(first.year, first.month)
    rows = db(EVENT_SELECT + " WHERE e.event_date BETWEEN %s AND %s GROUP BY e.id "
              "ORDER BY e.event_date, e.start_time NULLS FIRST, e.id", (weeks[0][0], weeks[-1][-1]))
    by_day = {}
    for e in rows:
        by_day.setdefault(e["event_date"], []).append(e)
    prev_month = (first - timedelta(days=1)).replace(day=1)
    next_month = (first + timedelta(days=32)).replace(day=1)
    month_events = [e for e in rows if e["event_date"].month == first.month]
    return render_template("calendar.html", first=first, weeks=weeks, by_day=by_day, month_events=month_events,
                           prev_month=prev_month, next_month=next_month)


def ics_escape(text):
    return (str(text or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
            .replace("\r\n", "\\n").replace("\n", "\\n"))


def ics_fold(line):
    """RFC 5545: lines over 75 octets continue on the next line after a space."""
    out, cur = [], b""
    for ch in line:
        b = ch.encode()
        if len(cur) + len(b) > (75 if not out else 74):
            out.append(cur.decode())
            cur = b""
        cur += b
    out.append(cur.decode())
    return "\r\n ".join(out)


def ics_event(e):
    d = e["event_date"]
    if e["start_time"]:   # floating local time: shows at that clock time in the reader's calendar
        start = datetime.combine(d, e["start_time"])
        end = datetime.combine(d, e["end_time"]) if e["end_time"] else start + timedelta(hours=1)
        when = [f"DTSTART:{start:%Y%m%dT%H%M%S}", f"DTEND:{end:%Y%m%dT%H%M%S}"]
    else:
        when = [f"DTSTART;VALUE=DATE:{d:%Y%m%d}", f"DTEND;VALUE=DATE:{d + timedelta(days=1):%Y%m%d}"]
    desc = "\n".join(x for x in [e["description"],
                                 f"Organizer: {e['organizer']}" if e.get("organizer") else "",
                                 f"Speaker: {e['speaker']}" if e.get("speaker") else ""] if x)
    lines = ["BEGIN:VEVENT", f"UID:event-{e['id']}@{request.host}",
             f"DTSTAMP:{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}", *when,
             f"SUMMARY:{ics_escape(e['title'])}", f"CATEGORIES:{ics_escape(e['category'])}",
             f"URL:{url_for('event_detail', event_id=e['id'], _external=True)}"]
    if e["venue"]:
        lines.append(f"LOCATION:{ics_escape(e['venue'])}")
    if desc:
        lines.append(f"DESCRIPTION:{ics_escape(desc)}")
    return lines + ["END:VEVENT"]


def ics_response(events, filename):
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Event Platform//EN", "CALSCALE:GREGORIAN",
             f"X-WR-CALNAME:{ics_escape(DEPT_NAME)}"]
    for e in events:
        lines += ics_event(e)
    lines.append("END:VCALENDAR")
    body = "\r\n".join(ics_fold(l) for l in lines) + "\r\n"
    return Response(body, mimetype="text/calendar",
                    headers={"Content-Disposition": f"attachment; filename={filename}"})


@app.route("/events/<int:event_id>.ics")
def event_ics(event_id):
    event = get_event(event_id)
    if not event:
        abort(404)
    return ics_response([event], f"event-{event_id}.ics")


@app.route("/calendar.ics")
def calendar_ics():
    return ics_response(list_events(when="upcoming"), "events.ics")


# ---- Admin dashboard ----
@app.route("/admin")
@admin_required
def dashboard():
    totals = db("""
        SELECT (SELECT COUNT(*) FROM events) AS events,
               (SELECT COUNT(*) FROM events WHERE event_date >= CURRENT_DATE) AS upcoming,
               (SELECT COUNT(*) FROM registrations WHERE status = 'confirmed') AS confirmed,
               (SELECT COUNT(*) FROM registrations WHERE status = 'waitlisted') AS waitlisted,
               (SELECT COUNT(*) FROM registrations r JOIN events e ON e.id = r.event_id
                 WHERE r.status = 'confirmed' AND e.event_date <= CURRENT_DATE) AS held_seats,
               (SELECT COUNT(*) FROM registrations r JOIN events e ON e.id = r.event_id
                 WHERE r.checked_in_at IS NOT NULL AND e.event_date <= CURRENT_DATE) AS held_attended
    """, fetch="one")
    totals["attendance_pct"] = (round(100 * totals["held_attended"] / totals["held_seats"])
                                if totals["held_seats"] else None)
    days = 30
    daily = db("""
        SELECT d::date AS day, COUNT(r.id) AS n
        FROM generate_series(CURRENT_DATE - %s, CURRENT_DATE, '1 day') d
        LEFT JOIN registrations r ON r.registered_at::date = d::date
        GROUP BY d ORDER BY d
    """, (days - 1,))
    by_category = db("""
        SELECT e.category, COUNT(r.id) AS n FROM events e
        LEFT JOIN registrations r ON r.event_id = e.id AND r.status = 'confirmed'
        GROUP BY e.category ORDER BY n DESC, e.category
    """)
    upcoming = db(EVENT_SELECT + " WHERE e.event_date >= CURRENT_DATE GROUP BY e.id "
                  "ORDER BY e.event_date, e.id LIMIT 10")
    recent = db("""
        SELECT r.student_name, r.student_email, r.registered_at, r.status, e.id AS event_id, e.title
        FROM registrations r JOIN events e ON e.id = r.event_id
        ORDER BY r.registered_at DESC, r.id DESC LIMIT 10
    """)
    return render_template("dashboard.html", t=totals, daily=daily, days=days, by_category=by_category,
                           daily_max=max([d["n"] for d in daily] + [1]),
                           cat_max=max([c["n"] for c in by_category] + [1]),
                           upcoming=upcoming, recent=recent)


@app.errorhandler(400)
@app.errorhandler(404)
@app.errorhandler(405)
@app.errorhandler(413)
def http_error(err):
    message = "That upload is too large." if err.code == 413 else err.description
    if request.path.startswith("/api/"):
        return jsonify({"error": message}), err.code
    return render_template("error.html", code=err.code, message=message), err.code


@app.errorhandler(500)
def server_error(err):
    msg = "Something went wrong on our side. Please try again in a moment."
    if request.path.startswith("/api/"):
        return jsonify({"error": msg}), 500
    try:
        return render_template("error.html", code=500, message=msg), 500
    except Exception:  # noqa: BLE001 - never fail while reporting a failure
        return msg, 500


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False)
