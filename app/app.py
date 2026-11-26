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
import qrcode
import qrcode.image.svg
from flask import (Flask, Response, abort, flash, g, jsonify, redirect, render_template, request,
                   session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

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
GUEST_REG_LIMIT = int(os.getenv("GUEST_REG_LIMIT", "30"))  # guest registrations per client IP per hour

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
CREATE TABLE IF NOT EXISTS students (
    id                  SERIAL PRIMARY KEY,
    name                VARCHAR(150) NOT NULL,
    email               VARCHAR(200) NOT NULL UNIQUE,
    password_hash       VARCHAR(255) NOT NULL,
    roll_no             VARCHAR(40),
    department          VARCHAR(150),
    year_of_study       SMALLINT,
    show_on_leaderboard BOOLEAN NOT NULL DEFAULT TRUE,
    created_at          TIMESTAMP NOT NULL DEFAULT NOW()
);
ALTER TABLE registrations ADD COLUMN IF NOT EXISTS student_id INTEGER REFERENCES students(id) ON DELETE SET NULL;
ALTER TABLE registrations ADD COLUMN IF NOT EXISTS ticket_code VARCHAR(16);
UPDATE registrations SET ticket_code = upper(substr(md5(random()::text || id::text || clock_timestamp()::text), 1, 12))
 WHERE ticket_code IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_registrations_ticket ON registrations (ticket_code);
CREATE INDEX IF NOT EXISTS idx_registrations_student ON registrations (student_id);
CREATE TABLE IF NOT EXISTS feedback (
    registration_id INTEGER PRIMARY KEY REFERENCES registrations(id) ON DELETE CASCADE,
    event_id        INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    rating          SMALLINT NOT NULL CHECK (rating BETWEEN 1 AND 5),
    comment         TEXT,
    created_at      TIMESTAMP NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS login_failures (
    key VARCHAR(255) NOT NULL,
    at  TIMESTAMP NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_login_failures ON login_failures (key, at);
CREATE TABLE IF NOT EXISTS rate_hits (
    key VARCHAR(255) NOT NULL,
    at  TIMESTAMP NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_rate_hits ON rate_hits (key, at);
CREATE TABLE IF NOT EXISTS announcements (
    id         SERIAL PRIMARY KEY,
    title      VARCHAR(200) NOT NULL,
    body       TEXT,
    level      VARCHAR(10) NOT NULL DEFAULT 'info',
    pinned     BOOLEAN NOT NULL DEFAULT FALSE,
    expires_on DATE,
    created_at TIMESTAMP NOT NULL DEFAULT NOW()
);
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
# Two separate roles: the admin (credentials from the Secret) and students (self sign-up accounts).
# A browser is logged in as at most one of them at a time.
def is_admin():
    return session.get("admin") is True


def current_student():
    """The logged-in student's row (cached per request), or None."""
    if "student" not in g:
        sid = session.get("student_id")
        g.student = None
        if sid:
            g.student = db("SELECT id, name, email, roll_no, department, year_of_study, show_on_leaderboard, "
                           "created_at FROM students WHERE id = %s", (sid,), fetch="one")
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


def student_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if not current_student():
            flash("Please log in to your student account first.", "warning")
            return redirect(url_for("login", next=request.full_path.rstrip("?")))
        return view(*args, **kwargs)
    return wrapper


def start_session(**values):
    """New session for a login (prevents session fixation); keeps this browser's guest registrations."""
    keep = my_reg_ids()
    session.clear()
    session.update(values)
    if keep:
        session["my_regs"] = keep


# Brute-force brake: 10 failed logins per client IP per 15 minutes, per login form. Counted in
# Postgres so the limit holds across gunicorn workers and Kubernetes replicas.
LOGIN_MAX_FAILS = 10


def _fail_key(kind):
    # remote_addr only: X-Forwarded-For is client-controlled unless a trusted proxy sets it.
    return f"{kind}:{request.remote_addr or '?'}"


def login_blocked(kind):
    row = db("SELECT COUNT(*) AS n FROM login_failures WHERE key = %s AND at > NOW() - INTERVAL '15 minutes'",
             (_fail_key(kind),), fetch="one")
    return row["n"] >= LOGIN_MAX_FAILS


def record_login(kind, ok):
    # A success doesn't clear the count: otherwise someone with their own account could log in
    # between guesses and never hit the limit. Old failures simply age out of the window.
    if not ok:
        db("WITH purge AS (DELETE FROM login_failures WHERE at < NOW() - INTERVAL '1 day') "
           "INSERT INTO login_failures (key) VALUES (%s)", (_fail_key(kind),), fetch=None)


RATE_MSG = "Too many registrations from your network. Please try again later."


def over_rate(kind, limit, window="1 hour"):
    """Count one request of `kind` for this client IP; True (and not counted) if it already made `limit`
    within `window`. Stored in Postgres so the limit holds across workers and replicas."""
    key = _fail_key(kind)
    row = db("SELECT COUNT(*) AS n FROM rate_hits WHERE key = %s AND at > NOW() - %s::interval",
             (key, window), fetch="one")
    if row["n"] >= limit:
        return True
    db("WITH purge AS (DELETE FROM rate_hits WHERE at < NOW() - INTERVAL '1 day') "
       "INSERT INTO rate_hits (key) VALUES (%s)", (key,), fetch=None)
    return False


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
            "reg_state": reg_state, "time_range": fmt_time_range, "my_count": len(my_reg_ids()),
            "student": current_student(), "stars": stars}


def stars(rating):
    """'★★★★☆' for a (possibly fractional) rating."""
    full = int(round(float(rating or 0)))
    return "★" * full + "☆" * (5 - full)


def safe_next(target):
    return target if target and target.startswith("/") and not target.startswith("//") else url_for("index")


@app.route("/login", methods=["GET", "POST"])
def login():
    """Student login."""
    if current_student():
        return redirect(url_for("student_home"))
    if request.method == "POST":
        if login_blocked("student"):
            flash("Too many failed attempts. Please wait 15 minutes and try again.", "danger")
            return render_template("login.html", mode="student", next=request.form.get("next", "")), 429
        email = request.form.get("email", "").strip().lower()
        row = db("SELECT id, name, password_hash FROM students WHERE email = %s", (email,), fetch="one")
        ok = bool(row) and check_password_hash(row["password_hash"], request.form.get("password", ""))
        record_login("student", ok)
        if ok:
            start_session(student_id=row["id"])
            flash(f"Welcome back, {row['name'].split()[0]}!", "success")
            return redirect(safe_next(request.form.get("next")) if request.form.get("next")
                            else url_for("student_home"))
        flash("Wrong email or password.", "danger")
    return render_template("login.html", mode="student", next=request.values.get("next", ""),
                           email=request.form.get("email", ""))


@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if is_admin():
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        if login_blocked("admin"):
            flash("Too many failed attempts. Please wait 15 minutes and try again.", "danger")
            return render_template("login.html", mode="admin", next=request.form.get("next", "")), 429
        user_ok = hmac.compare_digest(request.form.get("username", ""), ADMIN_USERNAME)
        pass_ok = hmac.compare_digest(request.form.get("password", ""), ADMIN_PASSWORD)
        record_login("admin", user_ok and pass_ok)
        if user_ok and pass_ok:
            start_session(admin=True)
            flash("Logged in as admin.", "success")
            return redirect(safe_next(request.form.get("next")) if request.form.get("next")
                            else url_for("dashboard"))
        flash("Wrong username or password.", "danger")
    return render_template("login.html", mode="admin", next=request.values.get("next", ""))


def parse_profile(form):
    """Shared by sign-up and profile editing. Returns (values, error)."""
    name = form.get("name", "").strip()
    if not name:
        return None, "Please enter your name."
    year = form.get("year_of_study", "").strip()
    if year and (not year.isdigit() or not 1 <= int(year) <= 6):
        return None, "Year of study must be between 1 and 6."
    return {"name": name[:150], "roll_no": form.get("roll_no", "").strip()[:40] or None,
            "department": form.get("department", "").strip()[:150] or None,
            "year_of_study": int(year) if year else None,
            "show_on_leaderboard": form.get("show_on_leaderboard") == "1"}, None


def check_new_password(pw, confirm):
    if len(pw) < 8:
        return "Your password must be at least 8 characters."
    if pw != confirm:
        return "The two passwords don't match."
    return None


@app.route("/signup", methods=["GET", "POST"])
def signup():
    if current_student():
        return redirect(url_for("student_home"))
    if request.method == "POST":
        values, error = parse_profile(request.form)
        email = request.form.get("email", "").strip().lower()
        if not error and not EMAIL_RE.match(email):
            error = "Please enter a valid email address."
        error = error or check_new_password(request.form.get("password", ""), request.form.get("confirm", ""))
        if not error:
            values.update(email=email[:200], password_hash=generate_password_hash(request.form["password"]))
            row = db("INSERT INTO students (name, email, password_hash, roll_no, department, year_of_study, "
                     "show_on_leaderboard) VALUES (%(name)s, %(email)s, %(password_hash)s, %(roll_no)s, "
                     "%(department)s, %(year_of_study)s, %(show_on_leaderboard)s) "
                     "ON CONFLICT (email) DO NOTHING RETURNING id", values, fetch="one")
            if row:
                start_session(student_id=row["id"])
                flash(f"Welcome, {values['name'].split()[0]}! Your account is ready.", "success")
                return redirect(safe_next(request.form.get("next")) if request.form.get("next")
                                else url_for("student_home"))
            error = "An account with that email already exists. Try logging in."
        flash(error, "danger")
    return render_template("signup.html", f=request.form, next=request.values.get("next", ""))


@app.route("/logout", methods=["POST"])
def logout():
    start_session()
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
    hero = db("""
        SELECT (SELECT COUNT(*) FROM events WHERE event_date >= CURRENT_DATE) AS upcoming,
               (SELECT COALESCE(SUM(GREATEST(e.seat_limit - (SELECT COUNT(*) FROM registrations r
                        WHERE r.event_id = e.id AND r.status = 'confirmed'), 0)), 0)
                  FROM events e WHERE e.event_date >= CURRENT_DATE) AS seats_left,
               (SELECT COUNT(*) FROM events WHERE event_date < CURRENT_DATE) AS past,
               (SELECT COUNT(*) FROM students) AS students
    """, fetch="one")
    return render_template("index.html", events=events, q=q, category=category, when=when,
                           filtered=filtered, past_count=hero["past"], hero=hero,
                           announcements=active_announcements())


def active_announcements(limit=5):
    return db("SELECT id, title, body, level, pinned, created_at FROM announcements "
              "WHERE expires_on IS NULL OR expires_on >= CURRENT_DATE "
              "ORDER BY pinned DESC, created_at DESC LIMIT %s", (limit,))


REG_COLUMNS = """id, student_name, student_email, registered_at, status, checked_in_at, student_id, ticket_code,
       CASE WHEN status = 'waitlisted' THEN
            ROW_NUMBER() OVER (PARTITION BY event_id, status ORDER BY registered_at, id) END AS waitlist_pos"""


def rating_summary(event_id):
    return db("SELECT COUNT(*) AS n, ROUND(AVG(rating), 1) AS avg FROM feedback WHERE event_id = %s",
              (event_id,), fetch="one")


@app.route("/events/<int:event_id>")
def event_detail(event_id):
    event = get_event(event_id)
    if not event:
        abort(404)
    regs = []
    if is_admin():
        regs = db(f"SELECT {REG_COLUMNS} FROM registrations WHERE event_id = %s "
                  "ORDER BY status = 'waitlisted', registered_at, id", (event_id,))
    mine = None
    st = current_student()
    if st:
        # Window first (positions across the whole event), then pick this student's row.
        mine = db(f"SELECT * FROM (SELECT {REG_COLUMNS} FROM registrations WHERE event_id = %s) r "
                  "WHERE r.student_id = %s", (event_id, st["id"]), fetch="one")
    reviews = db("SELECT rating, comment, created_at FROM feedback WHERE event_id = %s AND comment <> '' "
                 "ORDER BY created_at DESC LIMIT 6", (event_id,))
    return render_template("event_detail.html", e=event, regs=regs, state=reg_state(event), mine=mine,
                           rating=rating_summary(event_id), reviews=reviews)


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
def new_ticket_code():
    return secrets.token_hex(6).upper()   # 12 hex chars; printed on the e-ticket and inside its QR code


def do_register(event_id, name, email, student_id=None):
    """Returns a dict: ok, message, and on success cancel_code, ticket_code, status, reg_id (+ waitlist_position).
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
        code, ticket = secrets.token_hex(4).upper(), new_ticket_code()
        cur.execute("INSERT INTO registrations (event_id, student_name, student_email, cancel_code, status, "
                    "student_id, ticket_code) VALUES (%s,%s,%s,%s,%s,%s,%s) "
                    "ON CONFLICT (event_id, student_email) DO NOTHING RETURNING id",
                    (event_id, name[:150], email[:200], code, status, student_id, ticket))
        row = cur.fetchone()
        if not row:
            return fail(f"{email} is already registered for '{ev['title']}'.")
        result = {"ok": True, "cancel_code": code, "ticket_code": ticket, "status": status, "reg_id": row["id"]}
        if status == "confirmed":
            result["message"] = f"{name} registered for '{ev['title']}'."
        else:
            cur.execute("SELECT COUNT(*) AS n FROM registrations WHERE event_id=%s AND status='waitlisted' "
                        "AND id <= %s", (event_id, row["id"]))
            result["waitlist_position"] = cur.fetchone()["n"]
            result["message"] = (f"'{ev['title']}' is full, so {name} is #{result['waitlist_position']} on the "
                                 "waitlist and will get a seat automatically if one frees up.")
        return result


CODE_BLOCKED_MSG = "Too many wrong codes. Please wait 15 minutes and try again."


def do_cancel(email, code):
    """Returns (ok, message)."""
    if not email or not code:
        return False, "Email and cancellation code are required."
    if login_blocked("code"):   # same brute-force brake as logins: cancel codes are secrets too
        return False, CODE_BLOCKED_MSG
    attended = db("SELECT 1 FROM registrations WHERE student_email = %s AND cancel_code = %s "
                  "AND checked_in_at IS NOT NULL", (email, code.upper()), fetch="one")
    if attended:
        return False, "You've already been checked in at this event, so the registration can't be cancelled."
    result = cancel_registration("r.student_email = %s AND r.cancel_code = %s AND r.checked_in_at IS NULL",
                                 (email, code.upper()))
    if not result:
        record_login("code", False)
        return False, "No registration matches that email and code."
    return True, f"Your registration for '{result[0]}' has been cancelled."


@app.route("/events/<int:event_id>/register", methods=["POST"])
def register(event_id):
    st = current_student()
    if st:   # one click for logged-in students: name/email come from the account
        res = do_register(event_id, st["name"], st["email"], student_id=st["id"])
    elif over_rate("register", GUEST_REG_LIMIT):
        res = {"ok": False, "message": RATE_MSG}
    else:
        res = do_register(event_id, request.form.get("name", "").strip(),
                          request.form.get("email", "").strip().lower())
    if res["ok"]:
        if st:
            flash(f"{res['message']} Your e-ticket is ready on your dashboard.",
                  "success" if res["status"] == "confirmed" else "info")
            return redirect(url_for("ticket", code=res["ticket_code"]))
        remember_reg(res["reg_id"])
        flash(f"{res['message']} Your cancellation code is {res['cancel_code']}. Your e-ticket is saved under "
              "'My registrations' in this browser.", "success" if res["status"] == "confirmed" else "info")
    else:
        flash(res["message"], "danger")
    return redirect(safe_next(request.form.get("next")))


REG_WITH_EVENT = f"""
SELECT r.*, e.title, e.event_date, e.start_time, e.end_time, e.venue, e.category, f.rating
FROM (SELECT {REG_COLUMNS}, event_id, cancel_code FROM registrations) r
JOIN events e ON e.id = r.event_id
LEFT JOIN feedback f ON f.registration_id = r.id
"""
REG_ORDER = " ORDER BY e.event_date < CURRENT_DATE, e.event_date, e.start_time NULLS FIRST"


@app.route("/my-registrations", methods=["GET", "POST"])
def my_registrations():
    """Guests: registrations remembered by this browser. Students: email + code links a guest
    registration to their account."""
    st = current_student()
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        code = request.form.get("code", "").strip().upper()
        blocked = login_blocked("code")
        row = db("SELECT id, student_id FROM registrations WHERE student_email = %s AND cancel_code = %s",
                 (email, code), fetch="one") if email and code and not blocked else None
        if blocked:
            flash(CODE_BLOCKED_MSG, "danger")
        elif not row:
            if email and code:
                record_login("code", False)
            flash("No registration matches that email and code.", "danger")
        elif st:
            if row["student_id"] not in (None, st["id"]):
                flash("That registration already belongs to another account.", "danger")
            else:
                db("UPDATE registrations SET student_id = %s WHERE id = %s", (st["id"], row["id"]), fetch=None)
                flash("Registration linked to your account.", "success")
                return redirect(url_for("student_home"))
        else:
            remember_reg(row["id"])
            flash("Registration added to this list.", "success")
            return redirect(url_for("my_registrations"))
    if st and request.method == "GET":
        return redirect(url_for("student_home"))
    ids = my_reg_ids()
    regs = []
    if ids:
        regs = db(REG_WITH_EVENT + " WHERE r.id = ANY(%s)" + REG_ORDER, (ids,))
        found = {r["id"] for r in regs}
        if len(found) != len(ids):   # forget registrations that were cancelled or deleted elsewhere
            session["my_regs"] = [i for i in ids if i in found]
    return render_template("my_registrations.html", regs=regs, email=request.form.get("email", ""))


def owns_registration(reg_id):
    st = current_student()
    if reg_id in my_reg_ids():
        return True
    return bool(st) and bool(db("SELECT 1 FROM registrations WHERE id = %s AND student_id = %s",
                                (reg_id, st["id"]), fetch="one"))


@app.route("/my-registrations/<int:reg_id>/cancel", methods=["POST"])
def my_registration_cancel(reg_id):
    if not owns_registration(reg_id):
        abort(404)
    back = url_for("student_home") if current_student() else url_for("my_registrations")
    if db("SELECT 1 FROM registrations WHERE id = %s AND checked_in_at IS NOT NULL", (reg_id,), fetch="one"):
        flash("You've already been checked in at this event, so the registration can't be cancelled.", "warning")
        return redirect(back)
    result = cancel_registration("r.id = %s AND r.checked_in_at IS NULL", (reg_id,))
    session["my_regs"] = [i for i in my_reg_ids() if i != reg_id]
    flash(f"Your registration for '{result[0]}' has been cancelled." if result else "That registration no longer exists.",
          "success" if result else "warning")
    return redirect(back)


# ---- Student area: dashboard, profile, badges, leaderboard ----
STUDENT_STATS = """
SELECT s.*, attended * 10 + registered * 2 + reviews * 3 AS points FROM (
  SELECT st.id, st.name, st.email, st.roll_no, st.department, st.year_of_study, st.show_on_leaderboard,
         st.created_at,
         COUNT(r.id) FILTER (WHERE r.status = 'confirmed')                     AS registered,
         COUNT(r.checked_in_at)                                                AS attended,
         COUNT(DISTINCT e.category) FILTER (WHERE r.checked_in_at IS NOT NULL) AS categories,
         COUNT(f.registration_id)                                              AS reviews,
         COUNT(r.id) FILTER (WHERE r.status = 'confirmed'
                               AND r.registered_at::date <= e.event_date - 7)  AS early
  FROM students st
  LEFT JOIN registrations r ON r.student_id = st.id
  LEFT JOIN events e ON e.id = r.event_id
  LEFT JOIN feedback f ON f.registration_id = r.id
  GROUP BY st.id
) s
"""
POINTS_RULES = [("Attend an event (checked in)", 10), ("Confirmed registration", 2), ("Leave feedback", 3)]
BADGES = [  # key, name, icon, description, stat, target
    ("first-step", "First Step", "bi-flag-fill", "Attend your first event", "attended", 1),
    ("regular", "Regular", "bi-calendar-check-fill", "Attend 3 events", "attended", 3),
    ("champion", "Event Champion", "bi-trophy-fill", "Attend 10 events", "attended", 10),
    ("explorer", "Explorer", "bi-compass-fill", "Attend events in 3 different categories", "categories", 3),
    ("voice", "Voice of the Crowd", "bi-chat-heart-fill", "Leave feedback on 3 events", "reviews", 3),
    ("early-bird", "Early Bird", "bi-alarm-fill", "Register a week or more ahead, 3 times", "early", 3),
]


def badges_for(stats):
    return [{"key": k, "name": n, "icon": i, "desc": d, "target": t, "progress": min(stats[s], t),
             "earned": stats[s] >= t} for k, n, i, d, s, t in BADGES]


def leaderboard_rows(limit=20):
    return db(f"SELECT * FROM ({STUDENT_STATS}) x WHERE show_on_leaderboard AND points > 0 "
              "ORDER BY points DESC, attended DESC, name LIMIT %s", (limit,))


@app.route("/me")
@student_required
def student_home():
    st = current_student()
    stats = db(f"SELECT * FROM ({STUDENT_STATS}) x WHERE id = %s", (st["id"],), fetch="one")
    regs = db(REG_WITH_EVENT + " WHERE r.student_id = %s" + REG_ORDER, (st["id"],))
    upcoming = [r for r in regs if r["event_date"] >= date.today()]
    past = [r for r in regs if r["event_date"] < date.today()]
    rank = None
    if stats["show_on_leaderboard"] and stats["points"] > 0:
        rank = db(f"SELECT COUNT(*) + 1 AS n FROM ({STUDENT_STATS}) x WHERE show_on_leaderboard "
                  "AND points > %s", (stats["points"],), fetch="one")["n"]
    # Suggestions: upcoming open events they haven't joined, favourite categories first.
    suggestions = db(EVENT_SELECT + """
        WHERE e.event_date >= CURRENT_DATE
          AND NOT EXISTS (SELECT 1 FROM registrations x WHERE x.event_id = e.id
                          AND (x.student_id = %(sid)s OR x.student_email = %(email)s))
        GROUP BY e.id
        ORDER BY (SELECT COUNT(*) FROM registrations y JOIN events ye ON ye.id = y.event_id
                  WHERE y.student_id = %(sid)s AND ye.category = e.category) DESC, e.event_date
        LIMIT 3""", {"sid": st["id"], "email": st["email"]})
    return render_template("student_home.html", stats=stats, badges=badges_for(stats), upcoming=upcoming,
                           past=past, rank=rank, suggestions=suggestions, announcements=active_announcements(),
                           points_rules=POINTS_RULES)


@app.route("/me/profile", methods=["GET", "POST"])
@student_required
def student_profile():
    st = current_student()
    if request.method == "POST":
        if request.form.get("action") == "password":
            row = db("SELECT password_hash FROM students WHERE id = %s", (st["id"],), fetch="one")
            error = None
            if not check_password_hash(row["password_hash"], request.form.get("current", "")):
                error = "Your current password is wrong."
            error = error or check_new_password(request.form.get("password", ""), request.form.get("confirm", ""))
            if error:
                flash(error, "danger")
            else:
                db("UPDATE students SET password_hash = %s WHERE id = %s",
                   (generate_password_hash(request.form["password"]), st["id"]), fetch=None)
                flash("Password changed.", "success")
                return redirect(url_for("student_profile"))
        else:
            values, error = parse_profile(request.form)
            if error:
                flash(error, "danger")
            else:
                values["id"] = st["id"]
                db("UPDATE students SET name = %(name)s, roll_no = %(roll_no)s, department = %(department)s, "
                   "year_of_study = %(year_of_study)s, show_on_leaderboard = %(show_on_leaderboard)s "
                   "WHERE id = %(id)s", values, fetch=None)
                flash("Profile saved.", "success")
                return redirect(url_for("student_profile"))
    return render_template("profile.html", f=request.form if request.method == "POST" else st)


@app.route("/leaderboard")
def leaderboard():
    return render_template("leaderboard.html", rows=leaderboard_rows(), points_rules=POINTS_RULES,
                           badge_list=BADGES)


# ---- E-tickets, QR codes, feedback, certificates ----
TICKET_SELECT = """
SELECT r.id, r.event_id, r.student_name, r.student_email, r.status, r.checked_in_at, r.registered_at,
       r.ticket_code, r.student_id, e.title, e.event_date, e.start_time, e.end_time, e.venue, e.category,
       e.organizer, e.speaker, f.rating, f.comment
FROM registrations r JOIN events e ON e.id = r.event_id
LEFT JOIN feedback f ON f.registration_id = r.id
WHERE r.ticket_code = %s
"""


def get_ticket(code):
    t = db(TICKET_SELECT, ((code or "").strip().upper(),), fetch="one")
    if not t:
        abort(404)
    return t


def mask_email(email):
    user, _, domain = email.partition("@")
    return (user[:2] + "•" * max(1, len(user) - 2)) + "@" + domain


def qr_svg_response(data):
    img = qrcode.make(data, image_factory=qrcode.image.svg.SvgPathImage, box_size=10, border=2)
    buf = io.BytesIO()
    img.save(buf)
    return Response(buf.getvalue(), mimetype="image/svg+xml", headers={"Cache-Control": "private, max-age=3600"})


@app.route("/tickets/<code>")
def ticket(code):
    t = get_ticket(code)
    return render_template("ticket.html", t=t, masked=mask_email(t["student_email"]),
                           can_feedback=t["status"] == "confirmed" and t["event_date"] <= date.today(),
                           can_certificate=t["checked_in_at"] is not None)


@app.route("/tickets/<code>/qr.svg")
def ticket_qr(code):
    t = get_ticket(code)
    target = (url_for("verify_certificate", code=t["ticket_code"], _external=True) if request.args.get("for") == "verify"
              else url_for("admin_checkin", code=t["ticket_code"], _external=True))
    return qr_svg_response(target)


@app.route("/tickets/<code>/feedback", methods=["POST"])
def ticket_feedback(code):
    t = get_ticket(code)
    if t["status"] != "confirmed" or t["event_date"] > date.today():
        flash("Feedback opens on the day of the event.", "warning")
        return redirect(url_for("ticket", code=t["ticket_code"]))
    try:
        rating = int(request.form.get("rating", ""))
    except ValueError:
        rating = 0
    if not 1 <= rating <= 5:
        flash("Please choose a rating from 1 to 5 stars.", "danger")
        return redirect(url_for("ticket", code=t["ticket_code"]) + "#feedback")
    db("INSERT INTO feedback (registration_id, event_id, rating, comment) VALUES (%s, %s, %s, %s) "
       "ON CONFLICT (registration_id) DO UPDATE SET rating = EXCLUDED.rating, comment = EXCLUDED.comment, "
       "created_at = NOW()", (t["id"], t["event_id"], rating, request.form.get("comment", "").strip()[:1000]),
       fetch=None)
    flash("Thanks for your feedback!" + ("" if t["rating"] else " (+3 points)" if t["student_id"] else ""), "success")
    return redirect(url_for("ticket", code=t["ticket_code"]))


@app.route("/tickets/<code>/certificate")
def certificate(code):
    t = get_ticket(code)
    if not t["checked_in_at"]:
        flash("Certificates are available once you've been checked in at the event.", "warning")
        return redirect(url_for("ticket", code=t["ticket_code"]))
    return render_template("certificate.html", t=t)


@app.route("/verify/<code>")
def verify_certificate(code):
    t = db(TICKET_SELECT, ((code or "").strip().upper(),), fetch="one")
    return render_template("verify.html", t=t if t and t["checked_in_at"] else None, code=code.upper())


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
    if over_rate("register", GUEST_REG_LIMIT):
        return jsonify({"ok": False, "message": RATE_MSG}), 429
    data = request.get_json(silent=True) or {}
    res = do_register(event_id, str(data.get("name", "")).strip(), str(data.get("email", "")).strip().lower())
    res.pop("reg_id", None)
    return jsonify(res), (201 if res["ok"] else 409)


@app.route("/api/registrations/cancel", methods=["POST"])
def api_cancel():
    data = request.get_json(silent=True) or {}
    ok, msg = do_cancel(str(data.get("email", "")).strip().lower(), str(data.get("code", "")).strip())
    return jsonify({"ok": ok, "message": msg}), (200 if ok else 429 if msg == CODE_BLOCKED_MSG else 404)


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
                 WHERE r.checked_in_at IS NOT NULL AND e.event_date <= CURRENT_DATE) AS held_attended,
               (SELECT COUNT(*) FROM students) AS students,
               (SELECT COUNT(*) FROM students WHERE created_at >= NOW() - INTERVAL '7 days') AS new_students,
               (SELECT ROUND(AVG(rating), 1) FROM feedback) AS avg_rating,
               (SELECT COUNT(*) FROM feedback) AS reviews,
               (SELECT COUNT(*) FROM registrations r JOIN events e ON e.id = r.event_id
                 WHERE r.checked_in_at IS NOT NULL AND e.event_date = CURRENT_DATE) AS checked_in_today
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
        ORDER BY r.registered_at DESC, r.id DESC LIMIT 8
    """)
    # Last 6 held events: seats taken vs. actually attended.
    turnout = db(EVENT_SELECT + " WHERE e.event_date <= CURRENT_DATE GROUP BY e.id "
                 "ORDER BY e.event_date DESC, e.id DESC LIMIT 6")[::-1]
    top_rated = db("""
        SELECT e.id, e.title, e.event_date, ROUND(AVG(f.rating), 1) AS avg, COUNT(*) AS n
        FROM feedback f JOIN events e ON e.id = f.event_id
        GROUP BY e.id ORDER BY avg DESC, n DESC LIMIT 5
    """)
    feedback = db("""
        SELECT f.rating, f.comment, f.created_at, e.id AS event_id, e.title
        FROM feedback f JOIN events e ON e.id = f.event_id WHERE f.comment <> ''
        ORDER BY f.created_at DESC LIMIT 4
    """)
    return render_template("dashboard.html", t=totals, daily=daily, days=days, by_category=by_category,
                           daily_max=max([d["n"] for d in daily] + [1]),
                           cat_max=max([c["n"] for c in by_category] + [1]),
                           upcoming=upcoming, recent=recent, turnout=turnout,
                           turnout_max=max([e["registered"] for e in turnout] + [1]),
                           top_rated=top_rated, feedback=feedback, leaders=leaderboard_rows(5))


@app.route("/admin/announcements", methods=["GET", "POST"])
@admin_required
def admin_announcements():
    if request.method == "POST":
        title = request.form.get("title", "").strip()
        level = request.form.get("level", "info")
        expires = request.form.get("expires_on", "").strip()
        error = None if title else "The announcement needs a title."
        try:
            expires = date.fromisoformat(expires) if expires else None
        except ValueError:
            error = "Please enter a valid expiry date."
        if error:
            flash(error, "danger")
        else:
            db("INSERT INTO announcements (title, body, level, pinned, expires_on) VALUES (%s, %s, %s, %s, %s)",
               (title[:200], request.form.get("body", "").strip(),
                level if level in ("info", "success", "warning", "danger") else "info",
                request.form.get("pinned") == "1", expires), fetch=None)
            flash("Announcement published.", "success")
            return redirect(url_for("admin_announcements"))
    items = db("SELECT *, (expires_on IS NOT NULL AND expires_on < CURRENT_DATE) AS expired FROM announcements "
               "ORDER BY pinned DESC, created_at DESC")
    return render_template("admin_announcements.html", items=items, f=request.form)


@app.route("/admin/announcements/<int:ann_id>/delete", methods=["POST"])
@admin_required
def delete_announcement(ann_id):
    n = db("DELETE FROM announcements WHERE id = %s", (ann_id,), fetch=None)
    flash("Announcement deleted." if n else "Announcement not found.", "success" if n else "warning")
    return redirect(url_for("admin_announcements"))


@app.route("/admin/scan")
@admin_required
def admin_scan():
    today_events = db(EVENT_SELECT + " WHERE e.event_date = CURRENT_DATE GROUP BY e.id ORDER BY e.start_time NULLS FIRST")
    return render_template("admin_scan.html", today_events=today_events)


@app.route("/admin/checkin")
@admin_required
def admin_checkin_lookup():
    raw = request.args.get("code", "").strip()
    code = raw.rstrip("/").rsplit("/", 1)[-1].upper()   # accepts a bare code or a scanned check-in URL
    if not re.fullmatch(r"[0-9A-F]{6,16}", code):
        flash("That doesn't look like a ticket code.", "danger")
        return redirect(url_for("admin_scan"))
    return redirect(url_for("admin_checkin", code=code))


@app.route("/admin/checkin/<code>", methods=["GET", "POST"])
@admin_required
def admin_checkin(code):
    t = db(TICKET_SELECT, (code.upper(),), fetch="one")
    if not t:
        flash(f"No ticket with code {code.upper()}.", "danger")
        return redirect(url_for("admin_scan"))
    if request.method == "POST":
        if t["status"] != "confirmed":
            flash(f"{t['student_name']} is on the waitlist and has no seat.", "danger")
        elif t["checked_in_at"]:
            flash(f"{t['student_name']} was already checked in at {t['checked_in_at']:%H:%M}.", "warning")
        else:
            db("UPDATE registrations SET checked_in_at = NOW() WHERE id = %s AND checked_in_at IS NULL",
               (t["id"],), fetch=None)
            flash(f"✓ {t['student_name']} checked in to '{t['title']}'.", "success")
        return redirect(url_for("admin_scan"))
    return render_template("admin_checkin.html", t=t)


@app.route("/admin/students")
@admin_required
def admin_students():
    q = request.args.get("q", "").strip()
    sql, params = f"SELECT * FROM ({STUDENT_STATS}) x", []
    if q:
        like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        sql += " WHERE name ILIKE %s OR email ILIKE %s OR roll_no ILIKE %s OR department ILIKE %s"
        params = [like] * 4
    rows = db(sql + " ORDER BY created_at DESC LIMIT 500", params)
    return render_template("admin_students.html", rows=rows, q=q)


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
