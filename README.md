# Department Event Management Platform

A Flask + PostgreSQL web app for department seminars, workshops and student events. Admins post events with a
**seat limit**; students register, and once an event is full new registrations go on a **waitlist**.

It is packaged with **Docker**, deployed to **Kubernetes** (minikube), and shipped by a **Jenkins** pipeline that
pulls from **GitHub**, runs the tests, pushes the image to **Docker Hub** and deploys it. An **Ansible** playbook
is kept as a second, local deploy path.

```
GitHub ──poll──▶ Jenkins ──▶ test (pytest + Postgres) ──▶ build image ──▶ push to Docker Hub ──▶ deploy to minikube
```

```
Department-Event-Management-Platform/
├── app/                 Flask app, templates, tests, Dockerfile (test + runtime stages)
├── docker-compose.yml   Local test stack (app + postgres)
├── Jenkinsfile          CI/CD pipeline
├── jenkins/             Jenkins image (with docker + kubectl) and its compose file
├── scripts/             autopilot.ps1: save -> live, hands-free; jenkins-kubeconfig.ps1: gives Jenkins access to minikube
├── k8s/                 Namespace, ConfigMap, Secret, Postgres, App manifests
└── ansible/             inventory, setup.yml (tooling), deploy.yml (local minikube deploy)
```

## Roles

| | Students | Admins |
|---|---|---|
| Account creation | `/signup`: name, email, password, optional roll no / department / year | `/admin/signup`: name, email, password **and the admin signup code** |
| Login | `/login` | `/admin/login` |
| Can do | Browse events, open an event's full details, register | Post, edit and delete events; see registration counts, registered students and waitlists; remove a registration; export CSV |
| Can't do | Post or change events, see other students | Register for events |

- An email belongs to one account only, student or admin.
- The **admin signup code** comes from `ADMIN_SIGNUP_CODE` (Kubernetes Secret `app-secrets`). Without it nobody can
  create an admin account, and if it is not set at all, admin sign-up is switched off.
- Failed logins and wrong admin codes are limited to 10 per IP per 15 minutes (counted in Postgres, so the
  limit holds across replicas). Passwords are hashed; every form has a CSRF token.

## Seat limit and waitlist
- Every event has a seat limit (1 to `MAX_REGISTRATIONS`).
- While seats are free, a registration is **confirmed**. Once the event is full, students are **waitlisted** in
  the order they registered, and see their position (e.g. "Waitlist #2").
- When a seat frees up (an admin removes a registration, or raises the seat limit) the first waitlisted student
  gets it automatically.
- Admins track this on the **dashboard** (`/admin`: registered / seats and waitlisted per event), on each
  **event page** (registered students and the waitlist in order) and on **Waitlists** (`/admin/waitlist`:
  every waiting student across all events).

| Route | Who | Purpose |
|---|---|---|
| `GET /` | everyone | Event list (`q`, `category`, `when=upcoming\|past\|all`) |
| `GET /events/<id>` | everyone | Event details; students register here, admins also see registrations and the waitlist |
| `POST /events/<id>/register` | student | Register (confirmed, or waitlisted when full) |
| `GET/POST /signup`, `/login` | | Student sign-up / login |
| `GET/POST /admin/signup`, `/admin/login` | | Admin sign-up (needs the code) / login |
| `POST /logout` | | Log out |
| `GET /admin` | admin | Dashboard: totals, registrations per event, latest registrations |
| `GET /admin/waitlist` | admin | All waitlists |
| `GET/POST /events/add`, `/events/<id>/edit`, `POST /events/<id>/delete` | admin | Post / edit / delete events |
| `POST /events/<id>/registrations/<rid>/delete` | admin | Remove a registration (frees the seat for the waitlist) |
| `GET /events/<id>/registrations.csv` | admin | CSV of registered + waitlisted students |
| `GET /api/events`, `/api/events/<id>`, `/api/config` | everyone | Read-only JSON |
| `GET /health` | | Readiness check (verifies DB connectivity) |

## Configuration
| Variable | Source | Example |
|---|---|---|
| `DEPT_NAME`, `EVENT_CATEGORIES`, `MAX_REGISTRATIONS`, `REGISTRATION_OPEN`, `WELCOME_BANNER` | ConfigMap `event-config` | see `k8s/01-configmap.yaml` |
| `POSTGRES_DB/USER/PASSWORD` | Secret `db-credentials` | eventsdb / eventuser / eventpass |
| `DB_HOST`, `DB_PORT` | Deployment env | postgres / 5432 |
| `ADMIN_SIGNUP_CODE` | Secret `app-secrets` (created by Jenkins or `deploy.yml`, not in git) | random |
| `FLASK_SECRET_KEY` | Secret `app-secrets` | random; must be the same on every replica |

To read the admin signup code of a deployed cluster:
```bash
kubectl -n events get secret app-secrets -o jsonpath='{.data.ADMIN_SIGNUP_CODE}' | base64 -d; echo
```
(In PowerShell: `[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String((kubectl -n events get secret app-secrets -o jsonpath='{.data.ADMIN_SIGNUP_CODE}')))`)

---

## 1. Run locally with Docker Compose

Needs Docker Desktop running.
```bash
docker compose up --build -d
# open http://localhost:5000
# admin sign-up: http://localhost:5000/admin/signup with code  local-admin-code
docker compose down -v      # stop and delete the local DB volume
```

## 2. Run the tests

The tests run in the `test` stage of `app/Dockerfile` against a throw-away Postgres container (exactly what Jenkins does):
```bash
docker network create evtest
docker run -d --name evtest-db --network evtest -e POSTGRES_DB=eventsdb -e POSTGRES_USER=eventuser -e POSTGRES_PASSWORD=eventpass postgres:16-alpine
docker build --target test -t event-app-test app
docker run --rm --network evtest -e DB_HOST=evtest-db event-app-test
docker rm -f evtest-db && docker network rm evtest
```

## 3. CI/CD with GitHub, Jenkins and Docker Hub

### One-time setup
1. **Tools**: Docker Desktop, minikube (`winget install Kubernetes.minikube`) and kubectl (comes with Docker Desktop).
2. **Start minikube**:
   ```bash
   minikube start --driver=docker
   ```
3. **Start Jenkins** (can run before minikube is up):
   ```bash
   docker compose -f jenkins/docker-compose.yml up -d --build
   docker exec jenkins cat /var/jenkins_home/secrets/initialAdminPassword
   ```
   Open http://localhost:8080, paste the password, choose **Install suggested plugins** and create your Jenkins user.
4. **Docker Hub credential**: on hub.docker.com go to *Account settings → Personal access tokens* and create a
   token with *Read & Write* access. In Jenkins: *Manage Jenkins → Credentials → (global) → Add credentials →
   Username with password*. Username = your Docker Hub username, Password = the token, **ID = `dockerhub-creds`**.
5. **minikube credential**: in PowerShell run
   ```powershell
   .\scripts\jenkins-kubeconfig.ps1
   ```
   It connects the Jenkins container to minikube's network and writes `%USERPROFILE%\jenkins-kubeconfig.yaml`.
   In Jenkins add that file as *Secret file* with **ID = `kubeconfig-minikube`**.
6. **Pipeline job**: *New Item → Pipeline*, name `event-platform`. Under *Pipeline*: *Pipeline script from SCM*,
   SCM *Git*, Repository URL `https://github.com/Vaishnavi0812-hub/Department-Event-Management-Platform.git`,
   branch `*/main`, Script Path `Jenkinsfile`. Save, then **Build Now**.

### What a build does
| Stage | |
|---|---|
| Checkout | Clones the repo; tags the image `<build number>-<git sha>` |
| Test | Starts Postgres, builds the `test` image, runs pytest |
| Build & push | Builds the runtime image and pushes `<dockerhub-user>/event-app:<tag>` and `:latest` to Docker Hub |
| Deploy | Creates `app-secrets` on the first deploy, applies `k8s/`, points the app at the pushed image, waits for the rollout |

After the first build Jenkins checks GitHub every minute, so every `git push` to `main` is tested and deployed
automatically. (GitHub webhooks can't reach a Jenkins on `localhost`; polling avoids needing a public URL.)

Open the deployed app:
```bash
minikube service event-app -n events --url
```

> The Docker Hub repository is created public on the first push, so minikube can pull it without a password.
> After restarting the PC: start Docker Desktop and run `minikube start` (Jenkins restarts by itself).
### Hands-free mode

`scripts/autopilot.ps1` removes the remaining manual steps. It starts Docker Desktop, minikube and Jenkins if they are
not running, commits and pushes saved changes on `main` once files have been quiet for 15 seconds, reports when the new
version is live, and keeps the deployed app at http://localhost:8081.

```powershell
powershell -ExecutionPolicy Bypass -File scripts\autopilot.ps1
```

Every saved change is published to GitHub while it runs. Files that look like credentials are refused, and a change that
fails the tests is pushed but not deployed, so the previous version stays live.

> If minikube was deleted and recreated, run `scripts/jenkins-kubeconfig.ps1` again and update the credential.

## 4. Deploy with Ansible (alternative, Linux / WSL)

```bash
cd ansible
ansible-playbook setup.yml --ask-become-pass   # one-time: Docker, kubectl, minikube (Ubuntu/Debian)
ansible-playbook deploy.yml                    # builds event-app:1.0 locally, loads it into minikube, deploys
```
On the first deploy it creates `app-secrets` and prints the admin signup code once. To choose it yourself:
`ADMIN_SIGNUP_CODE='...' ansible-playbook deploy.yml`. This path uses the locally built image, not Docker Hub;
the next Jenkins build switches the cluster back to the Docker Hub image.

### Manual equivalent
```bash
minikube start --driver=docker
docker build -t event-app:1.0 app/
minikube image load event-app:1.0
kubectl apply -f k8s/00-namespace.yaml
kubectl -n events create secret generic app-secrets \
  --from-literal=ADMIN_SIGNUP_CODE="$(openssl rand -hex 8)" --from-literal=FLASK_SECRET_KEY="$(openssl rand -hex 32)"
kubectl apply -f k8s/
kubectl -n events rollout status deployment/event-app
minikube service event-app -n events --url
```

## Change config without rebuilding
```bash
kubectl -n events edit configmap event-config      # e.g. REGISTRATION_OPEN: "false"
kubectl -n events rollout restart deployment/event-app
```

## Useful commands
```bash
kubectl -n events get all
kubectl -n events logs -l app=event-app --tail=50
kubectl -n events exec -it deploy/postgres -- psql -U eventuser -d eventsdb -c 'select * from registrations;'
kubectl delete namespace events        # tear down
minikube stop
```

**Always run `minikube stop` before shutting down the machine**, so Postgres shuts down cleanly.
