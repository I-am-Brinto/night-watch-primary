# Night Watch — Production Deployment Guide

This guide covers deploying **Night Watch** to production for the **Byte City | RUET CSE Fest 2K27 AI Hackathon** evaluation window, along with the pre-submission verification checklist.

---

## Critical Operational Requirements

Before deploying to any cloud provider, verify these five non-negotiable runtime constraints:

1. **Single Replica + Single Worker (`--workers 1`)**
   - Night Watch stores per-session ledgers, active rulesets, feature histories, sequence buffers, and idempotency caches in process memory.
   - You **MUST** run **exactly 1 container replica** and **exactly 1 Uvicorn worker** (`--workers 1`).
   - Running multiple replicas or multiple workers will route sequential events from the same `session_id` to different memory spaces, causing `UNKNOWN_SESSION`, `STALE_SEQ`, broken balances, and inconsistent idempotency.

2. **Host-Provided `$PORT` Binding**
   - Cloud platforms inject a dynamic `PORT` environment variable at runtime.
   - The `Dockerfile` binds Uvicorn to `0.0.0.0:${PORT:-8000}` automatically via `exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1`.

3. **Health Check Budget (90 seconds)**
   - The evaluation harness polls `GET /health` and expects HTTP `200` with `{"status":"ok"}` within **90 seconds**.
   - With `python:3.12-slim` and zero external database dependencies, cold startup completes in ~1–3 seconds.

4. **Per-Request Timeout Budget (8 seconds on `POST /decide`)**
   - Each `POST /decide` call must respond within **8 seconds**.
   - Normal in-order requests complete in single-digit milliseconds; out-of-order events wait at most `gap_timeout_ms = 1500` ms before advancing, leaving ample headroom under 8s.
   - Ensure your platform/proxy request timeout is at least **15–30 seconds** so it never prematurely terminates a buffered request.

5. **48-Hour Continuous Uptime & Ephemeral Storage**
   - Your deployed HTTPS endpoint must remain continuously available for **48 hours** during evaluation.
   - Because state is **ephemeral (in-memory only)**, any container sleep, idle scale-to-zero, or unexpected restart wipes active sessions.
   - **Disable scale-to-zero / auto-suspend** and ensure sufficient RAM (512 MB minimum; 1 GB recommended for high-concurrency nights).

---

## Local Docker Verification

Test the exact production container locally before pushing to a cloud host:

```bash
docker build -t night-watch:latest .
docker run --rm -p 8080:8080 -e PORT=8080 night-watch:latest
```

In a second terminal, verify health and container `HEALTHCHECK` status:

```bash
curl -i http://localhost:8080/health
# HTTP/1.1 200 OK
# {"status":"ok"}
```

---

## Platform Deployment Guides

### Option 1: Render (Docker Web Service)

1. Push the repository to GitHub/GitLab.
2. In the Render Dashboard, click **New + -> Web Service** and connect the repository.
3. Configure the service:
   - **Runtime:** `Docker` (auto-detects `Dockerfile`).
   - **Instance Type:** Choose a paid always-on plan (e.g., **Starter** — free tier spins down after 15 minutes of inactivity and violates the 48-hour uptime & ephemeral state requirements).
   - **Scaling:** Manual scaling, **1 instance** (do not enable autoscaling).
   - **Health Check Path:** `/health`
   - **Environment Variables:**
     - `LOG_LEVEL=INFO`
     - *(Render injects `PORT` automatically — do not hardcode a conflicting port unless needed.)*
4. Deploy and wait for the status to become **Live**.
5. Verify `https://<your-service>.onrender.com/health` returns `{"status":"ok"}`.

---

### Option 2: Railway

1. In the Railway Dashboard, click **New Project -> Deploy from GitHub repo** and select the repository.
2. Railway automatically detects the `Dockerfile` and builds the image.
3. Under **Settings -> Deploy**:
   - **Replicas:** `1` (strictly single replica).
   - **Healthcheck Path:** `/health`
   - **Healthcheck Timeout:** `90` seconds.
   - **Serverless / App Sleeping:** **OFF** (must remain always-on for 48 hours).
4. Under **Variables**:
   - `LOG_LEVEL=INFO`
   - *(Railway injects `PORT` automatically.)*
5. Under **Settings -> Networking**, click **Generate Domain** to obtain your public HTTPS URL.
6. Verify `https://<your-app>.up.railway.app/health` returns `{"status":"ok"}`.

---

### Option 3: Fly.io

1. Install `flyctl` and authenticate (`fly auth login`).
2. Initialize the app without deploying yet:
   ```bash
   fly launch --no-deploy --dockerfile Dockerfile
   ```
3. Edit the generated `fly.toml` to guarantee **1 machine**, **no auto-stop**, and **`/health` checks**:
   ```toml
   primary_region = "sin" # Singapore (lowest latency to Bangladesh/Dhaka)

   [env]
     PORT = "8000"
     LOG_LEVEL = "INFO"

   [http_service]
     internal_port = 8000
     force_https = true
     auto_stop_machines = "off"
     auto_start_machines = true
     min_machines_running = 1

     [[http_service.checks]]
       grace_period = "10s"
       interval = "30s"
       method = "GET"
       timeout = "5s"
       path = "/health"

   [[vm]]
     memory = "1gb"
     cpu_kind = "shared"
     cpus = 1
   ```
4. Deploy with **exactly 1 machine** (prevent Fly from launching a 2-machine HA pair):
   ```bash
   fly deploy --ha=false
   ```
5. Confirm only 1 machine is running:
   ```bash
   fly status
   ```
6. Verify `https://<your-app>.fly.dev/health` returns `{"status":"ok"}`.

---

### Option 4: Google Cloud Run

1. Authenticate and set your GCP project:
   ```bash
   gcloud auth login
   gcloud config set project <YOUR_PROJECT_ID>
   ```
2. Deploy directly from source with **strictly 1 instance** (`--min-instances=1 --max-instances=1`) and CPU always allocated (`--no-cpu-throttling`) so background gap timers (`1500ms`) never stall:
   ```bash
   gcloud run deploy night-watch \
     --source . \
     --region asia-southeast1 \
     --allow-unauthenticated \
     --min-instances 1 \
     --max-instances 1 \
     --concurrency 100 \
     --cpu 1 \
     --memory 1Gi \
     --timeout 30 \
     --no-cpu-throttling \
     --set-env-vars LOG_LEVEL=INFO
   ```
   > **Why `--min-instances 1 --max-instances 1 --no-cpu-throttling`?**
   > - `min-instances=1` prevents scale-to-zero and preserves in-memory session state across idle gaps.
   > - `max-instances=1` ensures all requests for a `session_id` hit the same container process.
   > - `--no-cpu-throttling` keeps asyncio gap timers accurate between requests.
3. Verify `https://<your-cloud-run-url>/health` returns `{"status":"ok"}`.

---

## Pre-Submission Checklist (Problem Statement §13 & Rulebook §3.1)

Complete every item before submitting your endpoint URL and repository:

### Live Endpoint & Runtime
- [ ] Public HTTPS URL is live and accessible without authentication headers.
- [ ] `GET <BASE_URL>/health` returns HTTP `200` and exact JSON body `{"status":"ok"}` well within the **90-second** health check window.
- [ ] Deployment is locked to **1 replica / 1 instance** and **1 Uvicorn worker** (`--workers 1`).
- [ ] Auto-sleep / scale-to-zero is **disabled** to satisfy the **48-hour continuous uptime** requirement.
- [ ] Container binds dynamically to `$PORT` and passes Docker `HEALTHCHECK`.

### Functional & Performance Verification
- [ ] Full automated test suite passes locally (`pytest`).
- [ ] Night 0 fixture replay (`python scripts/replay_night0.py`) passes **100%** against the local server.
- [ ] Night 0 fixture replay passes **100%** against the live deployed HTTPS endpoint.
- [ ] All `POST /decide` responses complete well under the **8-second** per-request timeout budget.
- [ ] Malformed JSON / invalid payload returns `400` without consuming `seq` or mutating state.
- [ ] Out-of-order events, duplicate retries, and `409 PAYLOAD_MISMATCH` / `409 STALE_SEQ` behave per specification.

### Repository & Rulebook Compliance
- [ ] Repository contains `Dockerfile`, `requirements.txt`, `.env.example`, `README.md`, and `docs/deployment.md`.
- [ ] No secrets, API keys, `.env` files, or credentials are committed to the repository.
- [ ] `README.md` includes **Rulebook §4.1** disclosures (open-source libraries/frameworks used and AI coding assistant disclosure).
- [ ] Final submission form includes the exact base HTTPS URL (without a trailing slash or `/decide` suffix, unless specified by the form).
