# Deployment Guide – Tomato Live

Tomato Live supports both a **$0 Free Student Deployment** (no credit card required) and a **multi-service production deployment** (Docker Compose / Render paid / Railway).

---

## Option 1: $0 Free Deployment (No Credit Card Required)

Uses three completely free services:
1. **PostgreSQL 16** — [Neon](https://neon.tech) (free tier, no card)
2. **Redis** — [Redis Cloud](https://redis.io/try-free/) (free 30 MB, recommended for Celery — **no monthly command cap**!) or [Upstash](https://upstash.com) (free `rediss://` TLS supported automatically!)
3. **API + Celery Worker + Celery Beat** — **Render Free Web Service** (`plan: free`, single container running all 3 processes independently via [`scripts/start_all.sh`](../scripts/start_all.sh))

### Step 1: Create Free PostgreSQL on Neon
1. Sign up at https://neon.tech → create a free project.
2. Copy the **Connection string** (`postgresql://...`). *(Our app automatically converts `postgres://` and `postgresql://` to `postgresql+psycopg2://`.)*

### Step 2: Create Free Redis on Redis Cloud (Recommended)
1. Sign up at https://redis.io/try-free/ → create a free 30 MB database.
2. Copy the Redis URL: `redis://default:<password>@<host>:<port>`
   *(If you use Upstash `rediss://...`, TLS `ssl_cert_reqs=CERT_REQUIRED` is configured automatically in `app/workers/celery_app.py`.)*

### Step 3: Deploy Free Web Service on Render
1. Go to https://dashboard.render.com → **New +** → **Web Service** (create manually if Blueprint asks for card verification).
2. Connect your GitHub repo (`Aadarsh0905/Tomato-Project`).
3. Settings:
   - **Runtime:** `Docker`
   - **Branch:** `main`
   - **Instance Type:** **Free** ($0/month, no card required)
   - **Docker Command:** `sh /app/scripts/start_all.sh`
   - **Health Check Path:** `/health`
4. Add **Environment Variables**:
   - `DATABASE_URL` = `<your Neon postgresql:// URL>`
   - `REDIS_URL` = `<your Redis Cloud / Upstash URL>`
   - `CELERY_BROKER_URL` = `` *(leave blank so it reuses `REDIS_URL`)*
   - `CELERY_RESULT_BACKEND` = `` *(leave blank so it reuses `REDIS_URL`)*
   - `JWT_SECRET` = `<any strong 32+ char random string>`
   - `ENABLE_EVAL_ENDPOINTS` = `true` *(set to `false` after evaluation!)*
   - `PAYMENT_WEBHOOK_SECRET` = `whsec_aiopen_r2_test`
   - `APP_ENV` = `production`
   - `CELERY_WORKER_CONCURRENCY` = `2`
   - `DB_POOL_SIZE` = `5`
   - `DB_MAX_OVERFLOW` = `10`
   - `BEAT_OUTBOX_INTERVAL_SECONDS` = `10`
   - `BEAT_EXPIRE_INTERVAL_SECONDS` = `5`
   - `BEAT_RECONCILE_INTERVAL_SECONDS` = `15`
   - `BEAT_CLEANUP_INTERVAL_SECONDS` = `30`
   - `BEAT_HEARTBEAT_INTERVAL_SECONDS` = `30`
   - `BEAT_COUNTERS_INTERVAL_SECONDS` = `120`
   - Optional AI key (for live LLM tool calling instead of deterministic fallback):
     - `LLM_PROVIDER` = `gemini` *(or `groq` / `openai` / `openrouter`)*
     - `LLM_API_KEY` = `<your free Groq or Google AI Studio Gemini API key>`
     - `LLM_MODEL` = `gemini-2.0-flash` *(or `llama-3.3-70b-versatile`)*
5. Click **Create Web Service**.
6. Wait until build finishes and visit `https://<your-service>.onrender.com/ready` — confirm `"database":"ok"`, `"redis":"ok"`, `"worker_heartbeat":"ok"`.
7. Run the live smoke test from your terminal:
   ```bash
   python3 scripts/smoke_test.py --base-url https://<your-service>.onrender.com
   ```

> **Tip for Free AI Key:** Both **Google AI Studio (Gemini)** and **Groq** offer free API keys with no credit card required, and both work out of the box with `LLM_PROVIDER=gemini` or `LLM_PROVIDER=groq`.

> **Note:** Render Free sleeps after 15 minutes of inactivity (first request wakes it up in ~30–50 seconds). Hit `/health` right before your live walkthrough or automated test run to keep it warm!

---

## Option 2: Multi-Service Production Deployment (Docker Compose / Paid Render / Railway)

- **Local / VPS:** `docker compose up --build -d` (runs 5 separate containers: `api`, `worker`, `beat`, `postgres`, `redis`).
- **Railway:** See [`railway.json`](../railway.json) — deploy `api`, `worker`, and `beat` as 3 separate services sharing managed Postgres & Redis.

## SSE Reverse Proxy Notes

`GET /api/orders/{id}/track` sends:
- `Cache-Control: no-cache, no-transform`
- `Connection: keep-alive`
- `X-Accel-Buffering: no`
This prevents Nginx/Render/Railway from buffering SSE frames.
