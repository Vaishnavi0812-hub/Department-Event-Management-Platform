"""Department Event Management Platform - Flask + PostgreSQL.

Two kinds of accounts:
  * Students sign up at /signup. They browse events, open an event's details and register.
    Each event has a seat limit; once it is full, new registrations go on a waitlist and are
    promoted automatically (oldest first) when a seat frees up.
  * Admins sign up at /admin/signup with the admin signup code (ADMIN_SIGNUP_CODE). They post,
    edit and delete events and track confirmed and waitlisted registrations.
"""
import csv
import hmac
import io
import os
import re
import secrets
import threading
from datetime import date, time
from functools import wraps

import psycopg2
import psycopg2.extras
from flask import (Flask, Response, abort, flash, g, jsonify, redirect, render_template, request,
                   session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY", "dev-secret-change-me")
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  MAX_CONTENT_LENGTH=4 * 1024 * 1024)  # request cap; posters themselves are capped below

POSTER_MAX_BYTES = 2 * 1024 * 1024
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# ---- Configuration (from ConfigMap / Secret env vars) ----
DEPT_NAME = os.getenv("DEPT_NAME", "Department of Computer Science")
EVENT_CATEGORIES = [c.strip() for c in os.getenv("EVENT_CATEGORIES", "Seminar,Workshop,Student Event").split(",") if c.strip()]
MAX_REGISTRATIONS = int(os.getenv("MAX_REGISTRATIONS", "50"))
REGISTRATION_OPEN = os.getenv("REGISTRATION_OPEN", "true").strip().lower() in ("1", "true", "yes", "on")
WELCOME_BANNER = os.getenv("WELCOME_BANNER", "Welcome to the Department Event Portal!")
# Anyone creating an admin account must know this code. Empty = admin sign-up is switched off.
ADMIN_SIGNUP_CODE = os.getenv("ADMIN_SIGNUP_CODE", "")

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

# Additive only: safe to run against a database created by an earlier version (old extra
# tables and columns are left alone and simply not used).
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
ALTER TABLE events ADD COLUMN IF NOT EXISTS start_time   TIME;
ALTER TABLE events ADD COLUMN IF NOT EXISTS end_time     TIME;
ALTER TABLE events ADD COLUMN IF NOT EXISTS organizer    VARCHAR(200);
ALTER TABLE events ADD COLUMN IF NOT EXISTS speaker      VARCHAR(200);
ALTER TABLE events ADD COLUMN IF NOT EXISTS reg_deadline DATE;
CREATE TABLE IF NOT EXISTS students (
    id            SERIAL PRIMARY KEY,
    name          VARCHAR(150) NOT NULL,
    email         VARCHAR(200) NOT NULL UNIQUE,
    password_hash VARCHAR(255) NOT NULL,
    roll_no       VARCHAR(40),
    department    VARCHAR(150),
    year_of_study SMALLINT,
    created_at    TIMESTAMP NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS admins (
    id            SERIAL PRIMARY KEY,
    name          VARCHAR(150) NOT NULL,
    email         VARCHAR(200) NOT NULL UNIQUE,
    password_hash VARCHAR(255) NOT NULL,
    created_at    TIMESTAMP NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS registrations (
    id            SERIAL PRIMARY KEY,
    event_id      INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    student_name  VARCHAR(150) NOT NULL,
    student_email VARCHAR(200) NOT NULL,
    registered_at TIMESTAMP DEFAULT NOW(),
    UNIQUE (event_id, student_email)
);
ALTER TABLE registrations ADD COLUMN IF NOT EXISTS status VARCHAR(12) NOT NULL DEFAULT 'confirmed';
ALTER TABLE registrations ADD COLUMN IF NOT EXISTS student_id INTEGER REFERENCES students(id) ON DELETE SET NULL;
CREATE INDEX IF NOT EXISTS idx_registrations_student ON registrations (student_id);
CREATE TABLE IF NOT EXISTS login_failures (
    key VARCHAR(255) NOT NULL,
    at  TIMESTAMP NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_login_failures ON login_failures (key, at);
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
# Two separate account types, each with its own sign-up and login. A browser is logged in
# as at most one of them at a time.
def current_admin():
    """The logged-in admin's row (cached per request), or None."""
    if "admin" not in g:
        aid = session.get("admin_id")
        g.admin = db("SELECT id, name, email FROM admins WHERE id = %s", (aid,), fetch="one") if aid else None
        if aid and not g.admin:   # account deleted
            session.pop("admin_id", None)
    return g.admin


def is_admin():
    return current_admin() is not None


def current_student():
    """The logged-in student's row (cached per request), or None."""
    if "student" not in g:
        sid = session.get("student_id")
        g.student = None
        if sid:
            g.student = db("SELECT id, name, email, roll_no, department, year_of_study, created_at "
                           "FROM students WHERE id = %s", (sid,), fetch="one")
            if not g.student:   # account deleted
                session.pop("student_id", None)
    return g.student


def admin_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if not is_admin():
            flash("Please log in as admin to do that.", "warning")
            return redirect(url_for("admin_login", next=request.full_path.rstrip("?")))
        return view(*args, **kwargs)
    return wrapper


def start_session(**values):
    """New session for a login (prevents session fixation)."""
    session.clear()
    session.update(values)


# Brute-force brake: 10 failed attempts per client IP per 15 minutes, per form. Counted in
# Postgres so the limit holds across gunicorn workers and Kubernetes replicas.
LOGIN_MAX_FAILS = 10


def _fail_key(kind):
    # remote_addr only: X-Forwarded-For is client-controlled unless a trusted proxy sets it.
    return f"{kind}:{request.remote_addr or '?'}"


def login_blocked(kind):
    row = db("SELECT COUNT(*) AS n FROM login_failures WHERE key = %s AND at > NOW() - INTERVAL '15 minutes'",
             (_fail_key(kind),), fetch="one")
    return row["n"] >= LOGIN_MAX_FAILS


def record_failure(kind):
    # A success doesn't clear the count: otherwise someone with their own account could log in
    # between guesses and never hit the limit. Old failures simply age out of the window.
    db("WITH purge AS (DELETE FROM login_failures WHERE at < NOW() - INTERVAL '1 day') "
       "INSERT INTO login_failures (key) VALUES (%s)", (_fail_key(kind),), fetch=None)


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_hex(16)
    return session["csrf"]


@app.before_request
def check_csrf():
    if request.method == "POST":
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


@app.context_processor
def inject_globals():
    return {"dept": DEPT_NAME, "banner": WELCOME_BANNER, "reg_open": REGISTRATION_OPEN,
            "host": os.getenv("HOSTNAME", "local"), "is_admin": is_admin(), "admin": current_admin(),
            "csrf_token": csrf_token, "categories": EVENT_CATEGORIES, "max_reg": MAX_REGISTRATIONS,
            "today": date.today(), "reg_state": reg_state, "time_range": fmt_time_range,
            "student": current_student()}


def safe_next(target, default="index"):
    return target if target and target.startswith("/") and not target.startswith("//") else url_for(default)


def check_new_password(pw, confirm):
    if len(pw) < 8:
        return "Your password must be at least 8 characters."
    if pw != confirm:
        return "The two passwords don't match."
    return None


def parse_account_form(form):
    """Name, email and password, shared by both sign-up forms. Returns (name, email, error)."""
    name = form.get("name", "").strip()[:150]
    email = form.get("email", "").strip().lower()[:200]
    if not name:
        return name, email, "Please enter your name."
    if not EMAIL_RE.match(email):
        return name, email, "Please enter a valid email address."
    return name, email, check_new_password(form.get("password", ""), form.get("confirm", ""))


def email_taken(email):
    """An email belongs to one account only, student or admin."""
    return bool(db("SELECT 1 FROM students WHERE email = %s UNION ALL SELECT 1 FROM admins WHERE email = %s",
                   (email, email), fetch="one"))


# ---- Student accounts ----
@app.route("/signup", methods=["GET", "POST"])
def signup():
    if current_student():
        return redirect(url_for("index"))
    if request.method == "POST":
        name, email, error = parse_account_form(request.form)
        year = request.form.get("year_of_study", "").strip()
        if not error and year and (not year.isdigit() or not 1 <= int(year) <= 6):
            error = "Year of study must be between 1 and 6."
        if not error and email_taken(email):
            error = "An account with that email already exists. Try logging in."
        if not error:
            row = db("INSERT INTO students (name, email, password_hash, roll_no, department, year_of_study) "
                     "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (email) DO NOTHING RETURNING id",
                     (name, email, generate_password_hash(request.form["password"]),
                      request.form.get("roll_no", "").strip()[:40] or None,
                      request.form.get("department", "").strip()[:150] or None,
                      int(year) if year else None), fetch="one")
            if row:
                start_session(student_id=row["id"])
                flash(f"Welcome, {name.split()[0]}! Your student account is ready.", "success")
                return redirect(safe_next(request.form.get("next")))
            error = "An account with that email already exists. Try logging in."
        flash(error, "danger")
    return render_template("signup.html", mode="student", f=request.form, next=request.values.get("next", ""))


@app.route("/login", methods=["GET", "POST"])
def login():
    """Student login."""
    if current_student():
        return redirect(url_for("index"))
    if request.method == "POST":
        if login_blocked("student"):
            flash("Too many failed attempts. Please wait 15 minutes and try again.", "danger")
            return render_template("login.html", mode="student", next=request.form.get("next", "")), 429
        email = request.form.get("email", "").strip().lower()
        row = db("SELECT id, name, password_hash FROM students WHERE email = %s", (email,), fetch="one")
        if row and check_password_hash(row["password_hash"], request.form.get("password", "")):
            start_session(student_id=row["id"])
            flash(f"Welcome back, {row['name'].split()[0]}!", "success")
            return redirect(safe_next(request.form.get("next")))
        record_failure("student")
        flash("Wrong email or password.", "danger")
    return render_template("login.html", mode="student", next=request.values.get("next", ""),
                           email=request.form.get("email", ""))


# ---- Admin accounts ----
@app.route("/admin/signup", methods=["GET", "POST"])
def admin_signup():
    if is_admin():
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        if not ADMIN_SIGNUP_CODE:
            abort(403, "Admin sign-up is switched off on this server.")
        if login_blocked("admin-code"):
            flash("Too many wrong admin codes. Please wait 15 minutes and try again.", "danger")
            return render_template("signup.html", mode="admin", f=request.form, signup_enabled=True), 429
        name, email, error = parse_account_form(request.form)
        if not hmac.compare_digest(request.form.get("admin_code", "").strip(), ADMIN_SIGNUP_CODE):
            record_failure("admin-code")
            error = "That admin signup code is not correct."
        elif not error and email_taken(email):
            error = "An account with that email already exists."
        if not error:
            row = db("INSERT INTO admins (name, email, password_hash) VALUES (%s, %s, %s) "
                     "ON CONFLICT (email) DO NOTHING RETURNING id",
                     (name, email, generate_password_hash(request.form["password"])), fetch="one")
            if row:
                start_session(admin_id=row["id"])
                flash(f"Welcome, {name.split()[0]}! Your admin account is ready.", "success")
                return redirect(url_for("dashboard"))
            error = "An account with that email already exists."
        flash(error, "danger")
    return render_template("signup.html", mode="admin", f=request.form, signup_enabled=bool(ADMIN_SIGNUP_CODE))


@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if is_admin():
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        if login_blocked("admin"):
            flash("Too many failed attempts. Please wait 15 minutes and try again.", "danger")
            return render_template("login.html", mode="admin", next=request.form.get("next", "")), 429
        email = request.form.get("email", "").strip().lower()
        row = db("SELECT id, name, password_hash FROM admins WHERE email = %s", (email,), fetch="one")
        if row and check_password_hash(row["password_hash"], request.form.get("password", "")):
            start_session(admin_id=row["id"])
            flash(f"Logged in as admin ({row['name']}).", "success")
            return redirect(safe_next(request.form.get("next"), default="dashboard"))
        record_failure("admin")
        flash("Wrong email or password.", "danger")
    return render_template("login.html", mode="admin", next=request.values.get("next", ""),
                           email=request.form.get("email", ""))


@app.route("/logout", methods=["POST"])
def logout():
    start_session()
    flash("Logged out.", "info")
    return redirect(url_for("index"))


# ---- Events (everyone can browse; only admins change them) ----
@app.route("/")
def index():
    q = request.args.get("q", "").strip()
    category = request.args.get("category", "").strip()
    when = request.args.get("when", "upcoming")
    if when not in ("upcoming", "past", "all"):
        when = "upcoming"
    return render_template("index.html", events=list_events(q, category, when), q=q, category=category,
                           when=when, filtered=bool(q or category or when != "upcoming"))


REG_COLUMNS = """id, event_id, student_name, student_email, registered_at, status, student_id,
       CASE WHEN status = 'waitlisted' THEN
            ROW_NUMBER() OVER (PARTITION BY event_id, status ORDER BY registered_at, id) END AS waitlist_pos"""


def event_registrations(event_id):
    """(confirmed, waitlisted) lists for one event, each in arrival order."""
    regs = db(f"SELECT {REG_COLUMNS} FROM registrations WHERE event_id = %s ORDER BY registered_at, id",
              (event_id,))
    return [r for r in regs if r["status"] == "confirmed"], [r for r in regs if r["status"] == "waitlisted"]


@app.route("/events/<int:event_id>")
def event_detail(event_id):
    event = get_event(event_id)
    if not event:
        abort(404)
    confirmed, waitlisted, mine = [], [], None
    if is_admin():
        confirmed, waitlisted = event_registrations(event_id)
    st = current_student()
    if st:
        # Window first (positions across the whole event), then pick this student's row.
        mine = db(f"SELECT * FROM (SELECT {REG_COLUMNS} FROM registrations WHERE event_id = %s) r "
                  "WHERE r.student_id = %s", (event_id, st["id"]), fetch="one")
    return render_template("event_detail.html", e=event, confirmed=confirmed, waitlisted=waitlisted,
                           state=reg_state(event), mine=mine)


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
        return None, "Event type is required."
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
    return f" Moved from the waitlist into a seat: {', '.join(names)}." if names else ""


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
        flash(f"Event '{values['title']}' posted.", "success")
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
    return redirect(url_for("dashboard"))


@app.route("/events/<int:event_id>/registrations/<int:reg_id>/delete", methods=["POST"])
@admin_required
def remove_registration(event_id, reg_id):
    """Admin removes a registration; the freed seat goes to the first student on the waitlist."""
    with tx() as cur:
        # Same lock order as registering (event row first), so seat counts can't race.
        cur.execute("SELECT 1 FROM events WHERE id = %s FOR UPDATE", (event_id,))
        cur.execute("DELETE FROM registrations WHERE id = %s AND event_id = %s RETURNING student_name",
                    (reg_id, event_id))
        row = cur.fetchone()
        promoted = promote_waitlist(cur, event_id) if row else []
    if row:
        flash(f"Removed {row['student_name']}." + promoted_note(promoted), "success")
    else:
        flash("Registration not found.", "warning")
    return redirect(url_for("event_detail", event_id=event_id) + "#registrations")


def csv_safe(value):
    """Stop spreadsheet apps from treating user input as a formula."""
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@") else text


@app.route("/events/<int:event_id>/registrations.csv")
@admin_required
def export_registrations(event_id):
    if not get_event(event_id):
        abort(404)
    confirmed, waitlisted = event_registrations(event_id)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Name", "Email", "Status", "Waitlist position", "Registered at"])
    for r in confirmed + waitlisted:
        writer.writerow([csv_safe(r["student_name"]), csv_safe(r["student_email"]), r["status"],
                         r["waitlist_pos"] or "", r["registered_at"].strftime("%Y-%m-%d %H:%M")])
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=event-{event_id}-registrations.csv"})


# ---- Student registration ----
def do_register(event_id, st):
    """Register student row `st`. Returns a dict: ok, message, status (+ waitlist_position).
    The event row lock enforces the seat limit under concurrency; a full event puts students on the waitlist."""
    def fail(message):
        return {"ok": False, "message": message}

    if not REGISTRATION_OPEN:
        return fail("Registration is currently closed.")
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
        cur.execute("INSERT INTO registrations (event_id, student_name, student_email, status, student_id) "
                    "VALUES (%s,%s,%s,%s,%s) ON CONFLICT (event_id, student_email) DO NOTHING RETURNING id",
                    (event_id, st["name"], st["email"], status, st["id"]))
        row = cur.fetchone()
        if not row:
            return fail(f"You're already registered for '{ev['title']}'.")
        result = {"ok": True, "status": status}
        if status == "confirmed":
            result["message"] = f"You're registered for '{ev['title']}'. Your seat is confirmed."
        else:
            cur.execute("SELECT COUNT(*) AS n FROM registrations WHERE event_id=%s AND status='waitlisted' "
                        "AND id <= %s", (event_id, row["id"]))
            result["waitlist_position"] = cur.fetchone()["n"]
            result["message"] = (f"'{ev['title']}' is full, so you are #{result['waitlist_position']} on the "
                                 "waitlist. You'll get a seat automatically if one frees up.")
        return result


@app.route("/events/<int:event_id>/register", methods=["POST"])
def register(event_id):
    if is_admin():
        flash("Admin accounts can't register for events. Log in with a student account.", "warning")
        return redirect(url_for("event_detail", event_id=event_id))
    st = current_student()
    if not st:
        flash("Please log in to your student account to register.", "warning")
        return redirect(url_for("login", next=url_for("event_detail", event_id=event_id)))
    res = do_register(event_id, st)
    flash(res["message"], ("success" if res["status"] == "confirmed" else "info") if res["ok"] else "danger")
    return redirect(url_for("event_detail", event_id=event_id))


# ---- Read-only JSON API ----
def event_json(r):
    r = dict(r)
    state = reg_state(r)
    for k in ("event_date", "created_at", "reg_deadline"):
        r[k] = r[k].isoformat() if r.get(k) else None
    for k in ("start_time", "end_time"):
        r[k] = r[k].strftime("%H:%M") if r.get(k) else None
    poster_at = r.pop("poster_at", None)
    r["poster_url"] = (url_for("event_poster", event_id=r["id"], v=int(poster_at.timestamp()))
                       if poster_at else None)
    r["seats_left"] = max(0, r["seat_limit"] - r["registered"])
    r["registration"] = state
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


@app.route("/api/config")
def api_config():
    return jsonify({"DEPT_NAME": DEPT_NAME, "EVENT_CATEGORIES": EVENT_CATEGORIES,
                    "MAX_REGISTRATIONS": MAX_REGISTRATIONS, "REGISTRATION_OPEN": REGISTRATION_OPEN,
                    "WELCOME_BANNER": WELCOME_BANNER, "ADMIN_SIGNUP_ENABLED": bool(ADMIN_SIGNUP_CODE)})


@app.route("/health")
def health():
    try:
        ensure_schema()
        conn = get_conn()
        conn.close()
        return jsonify({"status": "ok", "db": "up"}), 200
    except Exception as exc:  # noqa: BLE001
        return jsonify({"status": "error", "db": str(exc)}), 503


# ---- Admin: tracking registrations and waitlists ----
@app.route("/admin")
@admin_required
def dashboard():
    totals = db("""
        SELECT (SELECT COUNT(*) FROM events) AS events,
               (SELECT COUNT(*) FROM events WHERE event_date >= CURRENT_DATE) AS upcoming,
               (SELECT COUNT(*) FROM registrations WHERE status = 'confirmed') AS confirmed,
               (SELECT COUNT(*) FROM registrations WHERE status = 'waitlisted') AS waitlisted,
               (SELECT COUNT(*) FROM students) AS students
    """, fetch="one")
    show = request.args.get("show", "upcoming")
    if show not in ("upcoming", "all"):
        show = "upcoming"
    events = list_events(when=show)
    recent = db("""
        SELECT r.student_name, r.student_email, r.registered_at, r.status, e.id AS event_id, e.title
        FROM registrations r JOIN events e ON e.id = r.event_id
        ORDER BY r.registered_at DESC, r.id DESC LIMIT 10
    """)
    return render_template("dashboard.html", t=totals, events=events, show=show, recent=recent)


@app.route("/admin/waitlist")
@admin_required
def admin_waitlist():
    """Every waitlisted student, grouped by event, in the order they'll get a seat."""
    rows = db(f"""
        SELECT w.*, e.title, e.event_date, e.seat_limit FROM (
            SELECT {REG_COLUMNS} FROM registrations) w
        JOIN events e ON e.id = w.event_id
        WHERE w.status = 'waitlisted'
        ORDER BY e.event_date < CURRENT_DATE, e.event_date, e.id, w.waitlist_pos
    """)
    groups = {}
    for r in rows:
        groups.setdefault(r["event_id"], {"title": r["title"], "event_date": r["event_date"],
                                          "seat_limit": r["seat_limit"], "rows": []})["rows"].append(r)
    return render_template("admin_waitlist.html", groups=groups, total=len(rows))


@app.errorhandler(400)
@app.errorhandler(403)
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
