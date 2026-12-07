"""Test setup: runs the Flask app against a real (throw-away) Postgres database.

The database comes from the usual env vars (DB_HOST, POSTGRES_DB, ...). Every test starts
with empty tables, so never point these tests at a database whose data you want to keep.
"""
import os
import sys
import time
from datetime import date, timedelta

import psycopg2
import pytest

os.environ.setdefault("ADMIN_SIGNUP_CODE", "test-admin-code")
os.environ.setdefault("FLASK_SECRET_KEY", "test-secret")
os.environ.setdefault("MAX_REGISTRATIONS", "50")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_module  # noqa: E402

ADMIN_CODE = os.environ["ADMIN_SIGNUP_CODE"]
CSRF = "test-csrf-token"


def _wait_for_db(timeout=60):
    """The Postgres container may still be starting when the tests begin."""
    deadline = time.time() + timeout
    while True:
        try:
            psycopg2.connect(**app_module.DB_CONFIG).close()
            return
        except psycopg2.OperationalError:
            if time.time() > deadline:
                raise
            time.sleep(1)


@pytest.fixture(scope="session", autouse=True)
def database():
    _wait_for_db()
    app_module.ensure_schema()


@pytest.fixture(autouse=True)
def clean_tables(database):
    app_module.db("TRUNCATE registrations, event_posters, events, students, admins, login_failures "
                  "RESTART IDENTITY CASCADE", fetch=None)


class Browser:
    """A test client that sends the CSRF token with every form post."""

    def __init__(self):
        self.client = app_module.app.test_client()
        with self.client.session_transaction() as s:
            s["csrf"] = CSRF

    def get(self, url, **kw):
        return self.client.get(url, **kw)

    def post(self, url, data=None, **kw):
        data = dict(data or {}, csrf_token=CSRF)
        resp = self.client.post(url, data=data, **kw)
        # Logging in starts a new session; put the token back for the next post.
        with self.client.session_transaction() as s:
            s.setdefault("csrf", CSRF)
        return resp


@pytest.fixture
def browser():
    return Browser


def signup_student(b, name="Asha Student", email="asha@college.edu"):
    return b.post("/signup", {"name": name, "email": email, "password": "password123", "confirm": "password123"})


def signup_admin(b, name="Ravi Admin", email="ravi@college.edu", code=ADMIN_CODE):
    return b.post("/admin/signup", {"name": name, "email": email, "password": "password123",
                                    "confirm": "password123", "admin_code": code})


def create_event(b, title="DevOps Workshop", seats=2, days_ahead=7):
    return b.post("/events/add", {"title": title, "category": "Workshop", "seat_limit": str(seats),
                                  "event_date": (date.today() + timedelta(days=days_ahead)).isoformat(),
                                  "venue": "Lab 1", "description": "Docker, Jenkins and Kubernetes"})


def event_id(title="DevOps Workshop"):
    return app_module.db("SELECT id FROM events WHERE title = %s", (title,), fetch="one")["id"]


def registrations(eid):
    return app_module.db("SELECT student_email, status FROM registrations WHERE event_id = %s "
                         "ORDER BY registered_at, id", (eid,))
