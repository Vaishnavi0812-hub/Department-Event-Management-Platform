from conftest import create_event, event_id, registrations, signup_admin, signup_student


def test_health(browser):
    resp = browser().get("/health")
    assert resp.status_code == 200
    assert resp.get_json() == {"status": "ok", "db": "up"}


# ---- Accounts ----
def test_student_signup_and_login(browser):
    b = browser()
    resp = signup_student(b)
    assert resp.status_code == 302
    b.post("/logout")
    resp = b.post("/login", {"email": "asha@college.edu", "password": "password123"})
    assert resp.status_code == 302
    assert b.get("/").status_code == 200


def test_admin_signup_needs_the_code(browser):
    b = browser()
    resp = signup_admin(b, code="wrong-code")
    assert resp.status_code == 200
    assert b"admin signup code is not correct" in resp.data
    assert not app_module_db("SELECT 1 FROM admins", fetch="one")

    resp = signup_admin(b)
    assert resp.status_code == 302 and resp.headers["Location"].endswith("/admin")
    assert b.get("/admin").status_code == 200


def test_admin_login_uses_admin_accounts_only(browser):
    signup_student(browser())
    b = browser()
    resp = b.post("/admin/login", {"email": "asha@college.edu", "password": "password123"})
    assert b"Wrong email or password" in resp.data      # a student can't log in as admin

    signup_admin(browser())
    resp = b.post("/admin/login", {"email": "ravi@college.edu", "password": "password123"})
    assert resp.status_code == 302


def test_one_email_one_account(browser):
    signup_student(browser())
    resp = signup_admin(browser(), email="asha@college.edu")
    assert b"already exists" in resp.data


# ---- Permissions ----
def test_only_admins_can_post_events(browser):
    student = browser()
    signup_student(student)
    resp = create_event(student)
    assert resp.status_code == 302 and "/admin/login" in resp.headers["Location"]
    assert student.get("/admin").status_code == 302
    assert student.get("/admin/waitlist").status_code == 302

    admin = browser()
    signup_admin(admin)
    assert create_event(admin).status_code == 302
    assert event_id()


def test_guests_must_log_in_to_register(browser):
    admin = browser()
    signup_admin(admin)
    create_event(admin)
    guest = browser()
    resp = guest.post(f"/events/{event_id()}/register", {"name": "Guest", "email": "g@x.com"})
    assert "/login" in resp.headers["Location"]
    assert registrations(event_id()) == []


def test_admins_cannot_register(browser):
    admin = browser()
    signup_admin(admin)
    create_event(admin)
    admin.post(f"/events/{event_id()}/register")
    assert registrations(event_id()) == []


def test_removed_student_features_are_gone(browser):
    b = browser()
    for url in ("/leaderboard", "/calendar", "/my-registrations", "/cancel", "/me", "/admin/scan"):
        assert b.get(url).status_code == 404, url


# ---- Seat limit and waitlist ----
def test_seat_limit_then_waitlist(browser):
    admin = browser()
    signup_admin(admin)
    create_event(admin, seats=2)
    eid = event_id()

    for i in range(4):
        s = browser()
        signup_student(s, name=f"Student {i}", email=f"s{i}@college.edu")
        s.post(f"/events/{eid}/register")

    assert [r["status"] for r in registrations(eid)] == ["confirmed", "confirmed", "waitlisted", "waitlisted"]

    page = admin.get(f"/events/{eid}").data
    assert b"s2@college.edu" in page and b"s3@college.edu" in page
    assert b"Waitlist" in page
    dash = admin.get("/admin").data
    assert b"2 / 2" in dash
    waitlist = admin.get("/admin/waitlist").data
    assert b"#1" in waitlist and b"#2" in waitlist


def test_student_sees_own_waitlist_position(browser):
    admin = browser()
    signup_admin(admin)
    create_event(admin, seats=1)
    eid = event_id()
    first, second = browser(), browser()
    signup_student(first, email="a@college.edu")
    first.post(f"/events/{eid}/register")
    signup_student(second, email="b@college.edu")
    second.post(f"/events/{eid}/register")
    assert b"Seat confirmed" in first.get(f"/events/{eid}").data
    assert b"Waitlist #1" in second.get(f"/events/{eid}").data


def test_no_double_registration(browser):
    admin = browser()
    signup_admin(admin)
    create_event(admin)
    s = browser()
    signup_student(s)
    s.post(f"/events/{event_id()}/register")
    s.post(f"/events/{event_id()}/register")
    assert len(registrations(event_id())) == 1


def test_removing_a_seat_promotes_the_waitlist(browser):
    admin = browser()
    signup_admin(admin)
    create_event(admin, seats=1)
    eid = event_id()
    for email in ("a@college.edu", "b@college.edu"):
        s = browser()
        signup_student(s, email=email)
        s.post(f"/events/{eid}/register")
    first = app_module_db("SELECT id FROM registrations WHERE student_email = 'a@college.edu'", fetch="one")
    admin.post(f"/events/{eid}/registrations/{first['id']}/delete")
    assert registrations(eid) == [{"student_email": "b@college.edu", "status": "confirmed"}]


def test_raising_the_seat_limit_promotes_the_waitlist(browser):
    admin = browser()
    signup_admin(admin)
    create_event(admin, seats=1)
    eid = event_id()
    for email in ("a@college.edu", "b@college.edu"):
        s = browser()
        signup_student(s, email=email)
        s.post(f"/events/{eid}/register")
    ev = app_module_db("SELECT * FROM events WHERE id = %s", (eid,), fetch="one")
    admin.post(f"/events/{eid}/edit", {"title": ev["title"], "category": ev["category"], "seat_limit": "2",
                                       "event_date": ev["event_date"].isoformat(), "venue": ev["venue"]})
    assert [r["status"] for r in registrations(eid)] == ["confirmed", "confirmed"]


def app_module_db(*args, **kwargs):
    import app
    return app.db(*args, **kwargs)
