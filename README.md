# Department Event Management Platform

A Flask + PostgreSQL web app for managing department seminars, workshops and student events:
add events, list events, and register students with a per-event **seat limit**.
It is packaged with Docker, deployed to Kubernetes (minikube), and automated with Ansible.

```
event-platform/
├── app/                 Flask app, requirements, Dockerfile
├── docker-compose.yml   Local test stack (app + postgres)
├── k8s/                 Namespace, ConfigMap, Secret, Postgres, App manifests
└── ansible/             inventory, setup.yml (tooling), deploy.yml (minikube deploy)
```

## Features
- **Modern campus UI** (Bootstrap 5 + custom indigo/violet theme): hero home page with live stats,
  responsive event cards, seat progress bars, dark mode toggle (remembered per browser)
- **Two separate logins**
  - **Students** sign up at `/signup` (name, email, password, optional roll no / department / year) and log in at `/login`.
    Logged-in students register in one click. They get a personal dashboard (`/me`), a profile page and a password change form
  - **Admin** logs in at `/admin/login` (credentials from the `app-secrets` Secret) and gets an admin area with a sidebar
  - **Guests** can still register with just name + email, as before
  - Passwords are hashed (werkzeug scrypt). Failed logins, and wrong cancellation codes, are limited to
    10 per IP per 15 minutes. Guest registrations (form and API) are limited to `GUEST_REG_LIMIT` per IP
    per hour (default 30; over the limit the API returns `429`). All counted in Postgres so the limits hold
    across workers and replicas
- **QR e-tickets**: every registration has a ticket (`/tickets/<code>`) with a QR code. The admin checks people in at
  `/admin/scan` with the in-page camera scanner (Chrome/Edge, HTTPS or localhost), a phone camera
  (the QR opens the check-in page), a USB barcode scanner, or by typing the code
- **Feedback & ratings**: from the event day on, attendees rate the event (1–5★) and comment from their ticket.
  Averages and comments show on the event page and the dashboard
- **Certificates**: checked-in attendees get a printable A4 certificate of participation, with a QR code that
  links to a public verification page (`/verify/<code>`)
- **Announcements** (admin): shown on the home page and every student dashboard, with optional pin and expiry date
- **Points, badges & leaderboard**: +10 per attended event, +2 per confirmed registration, +3 per feedback;
  6 badges (First Step, Regular, Event Champion, Explorer, Voice of the Crowd, Early Bird); public `/leaderboard`
  (students can opt out). Student dashboards also show "Recommended for you" events
- **Search & filter**: free-text search (title/description/venue), category filter, upcoming / past / all
- **Admin-only actions**: only the admin can add, edit or delete events and see who registered
- **Edit / delete events**: the seat limit can't be lowered below the number of confirmed seats
- **Richer events**: start/end time, organizer, speaker, registration deadline, and a poster image
  (PNG/JPEG/GIF/WebP, max 2 MB, stored in Postgres so every replica can serve it)
- **Waitlist**: when an event is full, students join a waitlist. When a seat frees up (cancellation,
  admin removal, or a higher seat limit) the earliest waitlisted student gets it automatically
- **Attendee list + CSV export** per event (admin only), with status, check-in and remove buttons
- **Attendance**: the admin checks students in on the event page. Attendance shows on the dashboard and in the CSV
- **Admin dashboard** (`/admin`): KPIs (upcoming, seats, waitlist, attendance, students, average rating),
  registrations per day (30 days), seats by category, turnout (seats vs attended) at recent events,
  top-rated events, latest feedback, most active students, fill level of upcoming events, latest sign-ups.
  There is also a student list (`/admin/students`) with search and per-student stats
- **My registrations**: each browser remembers the registrations made in it. Students can add
  registrations made elsewhere by entering the email and cancellation code, then cancel or leave the waitlist from that list.
  An email alone is not enough to see registrations, because emails are not verified
- **Calendar**: month view (`/calendar`) plus `.ics` downloads for one event or all upcoming events
- **Cancel registration**: students get an 8-character cancellation code when they register and can
  cancel at `/cancel` with their email + code, which frees the seat

| Route | Purpose |
|---|---|
| `GET /` | Events list. Query params: `q`, `category`, `when=upcoming\|past\|all` (default upcoming) |
| `GET /events/<id>` | Event details + register form (admin also sees registrations) |
| `GET/POST /events/add`, `/events/<id>/edit` | Create / edit an event (admin) |
| `POST /events/<id>/delete` | Delete an event and its registrations (admin) |
| `POST /events/<id>/register` | Register a student; joins the waitlist when full (blocked when past, after the deadline, duplicate email, or `REGISTRATION_OPEN=false`) |
| `GET /events/<id>/poster` | Event poster image |
| `GET /events/<id>.ics`, `GET /calendar.ics` | Calendar file for one event / all upcoming events |
| `GET /calendar?month=YYYY-MM` | Month calendar |
| `GET /events/<id>/registrations.csv` | Download registrations with status and check-in time (admin) |
| `POST /events/<id>/registrations/<rid>/checkin` | Toggle attendance check-in (admin) |
| `GET /admin` | Admin dashboard |
| `GET/POST /my-registrations` | This browser's registrations; add one with email + code |
| `POST /my-registrations/<rid>/cancel` | Cancel one of this browser's registrations |
| `GET/POST /cancel` | Cancel a registration with email + cancellation code |
| `GET/POST /signup`, `GET/POST /login` | Student sign-up / login |
| `GET/POST /admin/login`, `POST /logout` | Admin login / log out (either role) |
| `GET /me`, `GET/POST /me/profile` | Student dashboard; profile + password change |
| `GET /leaderboard` | Points leaderboard |
| `GET /tickets/<code>`, `GET /tickets/<code>/qr.svg` | E-ticket page and its QR code |
| `POST /tickets/<code>/feedback` | Rate an event (from the event day on) |
| `GET /tickets/<code>/certificate`, `GET /verify/<code>` | Printable certificate (after check-in); public verification |
| `GET /admin/scan`, `GET/POST /admin/checkin/<code>` | Ticket scanner and check-in confirmation (admin) |
| `GET/POST /admin/announcements` | Publish / delete announcements (admin) |
| `GET /admin/students` | Student accounts with stats (admin) |
| `GET /api/events` | JSON list (same `q` / `category` / `when` params, default `all`) |
| `GET /api/events/<id>` | JSON for one event |
| `POST /api/events/<id>/register` | `{"name": "...", "email": "..."}` → returns `cancel_code`, `ticket_code`, `status` (`confirmed`/`waitlisted`) and `waitlist_position` |
| `POST /api/registrations/cancel` | `{"email": "...", "code": "..."}` |
| `GET /api/config` | Shows the ConfigMap values the app is running with |
| `GET /health` | Readiness check (verifies DB connectivity) |

HTML forms are protected with a per-session CSRF token. Templates live in `app/templates/`.

## Configuration
| Variable | Source | Example |
|---|---|---|
| `DEPT_NAME` | ConfigMap `event-config` | Department of Computer Science |
| `EVENT_CATEGORIES` | ConfigMap | Seminar,Workshop,Student Event,Hackathon |
| `MAX_REGISTRATIONS` | ConfigMap | 50 |
| `REGISTRATION_OPEN` | ConfigMap | true / false |
| `WELCOME_BANNER` | ConfigMap | Welcome! Register early... |
| `POSTGRES_DB/USER/PASSWORD` | Secret `db-credentials` | eventsdb / eventuser / eventpass |
| `DB_HOST`, `DB_PORT` | Deployment env | postgres / 5432 |
| `ADMIN_USERNAME`, `ADMIN_PASSWORD` | Secret `app-secrets` (created by `deploy.yml`, not in git) | admin / random, printed by the playbook |
| `FLASK_SECRET_KEY` | Secret `app-secrets` (created by `deploy.yml`, not in git) | random; must be the same on every replica |
| `GUEST_REG_LIMIT` | Deployment env (optional) | 30 guest registrations per IP per hour |

---

## 1. One-time setup (needs sudo)

```bash
sudo apt update && sudo apt install -y ansible
cd ansible
ansible-playbook setup.yml --ask-become-pass
newgrp docker        # or log out and back in, so docker works without sudo
docker ps            # should work without sudo now
```

## 2. Local test with Docker Compose (optional)

```bash
docker compose up --build
# open http://localhost:5000
docker compose down -v      # stop and delete the local DB volume
```

## 3. Deploy to minikube with Ansible

```bash
cd ansible
ansible-playbook deploy.yml
```
This starts minikube (docker driver), builds `event-app:1.0`, loads it into minikube,
applies every manifest in `k8s/`, waits for both rollouts and prints the service URL.

On the first deploy it also creates the `app-secrets` Secret with a random admin password and session key,
and prints the admin login once (it also replaces the old `admin123` demo secret if a cluster still has it).
To choose the password yourself: `ADMIN_PASSWORD='...' ansible-playbook deploy.yml` on a first deploy.
To see it again later:
```bash
kubectl -n events get secret app-secrets -o jsonpath='{.data.ADMIN_PASSWORD}' | base64 -d; echo
```

The app is also reachable at `http://$(minikube ip):30080`.

### Manual equivalent
```bash
minikube start --driver=docker
docker build -t event-app:1.0 app/
minikube image load event-app:1.0
kubectl apply -f k8s/00-namespace.yaml
kubectl -n events create secret generic app-secrets --from-literal=ADMIN_USERNAME=admin \
  --from-literal=ADMIN_PASSWORD="$(openssl rand -base64 12)" --from-literal=FLASK_SECRET_KEY="$(openssl rand -hex 32)"
kubectl apply -f k8s/
kubectl -n events rollout status deployment/postgres
kubectl -n events rollout status deployment/event-app
minikube service event-app -n events --url
```

## 4. Demo: change config without rebuilding
```bash
kubectl -n events edit configmap event-config      # e.g. REGISTRATION_OPEN: "false"
kubectl -n events rollout restart deployment/event-app
```
Refresh the page: the banner/state changes, and the header shows which pod served the request.

## Useful commands
```bash
kubectl -n events get all
kubectl -n events logs -l app=event-app --tail=50
kubectl -n events exec -it deploy/postgres -- psql -U eventuser -d eventsdb -c 'select * from registrations;'
kubectl delete namespace events        # tear down
minikube stop
```

**Always run `minikube stop` before shutting down or rebooting the machine.** Otherwise the minikube
container is killed and Postgres doesn't shut down cleanly. It recovers from its write-ahead log on
the next start, but a clean stop avoids relying on crash recovery.
