# Tomato Live – Intelligent Order Dispatch and Real-Time Delivery Tracking Backend

Production-oriented backend built for **India AI Open Round 2 (Software Engineer – Backend, Build Category)**.

Tomato Live coordinates food delivery order lifecycles, high-frequency rider GPS ingestion, asynchronous concurrency-safe dispatch, real-time SSE tracking, HMAC-signed payment webhooks, and grounded AI customer support.

## Tech Stack

- **API**: Python 3.12, FastAPI, Pydantic v2
- **Persistence**: PostgreSQL 16, SQLAlchemy 2.x, Alembic
- **Geo / PubSub / Queue**: Redis 7 (`GEOADD`, `GEOSEARCH`, `ZSET`, Lua scripts, Pub/Sub), Celery 5 + Celery Beat
- **Auth & Security**: JWT (`PyJWT`), `bcrypt`, HMAC-SHA256 raw-body verification (`hmac.compare_digest`)
- **Real-Time**: Server-Sent Events (SSE) with bounded queues & heartbeats
- **AI Support**: OpenAI-compatible structured tool calling + deterministic delay classifier & fallback
- **Testing & Ops**: Pytest, HTTPX async simulator, Docker Compose, GitHub Actions CI, Render / Railway configs

## Architecture Overview

```mermaid
flowchart LR
    Client["Customer / Restaurant / Rider"] -->|REST + JWT / SSE| API["FastAPI API"]
    Pay["Payment Provider"] -->|HMAC Webhook| API
    API -->|ACID + Row Locks| PG[("PostgreSQL 16")]
    API -->|GEO / Lua / PubSub| RD[("Redis 7")]
    Beat["Celery Beat"] -->|1s-30s Schedules| RD
    Worker["Celery Worker"] -->|Outbox + Dispatch| PG
    Worker -->|GEOSEARCH + Publish| RD
    RD -->|Pub/Sub| API
    API -->|Read-Only Tools| LLM["LLM Provider"]
```

See detailed diagrams (including ER diagram) in [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

## Quick Start (Docker Compose)

```bash
cp .env.example .env
docker compose up --build -d
```

Services started:
- `api` — http://localhost:8000 (Swagger UI at `/docs`, OpenAPI at `/openapi.json`)
- `postgres` — localhost:5432
- `redis` — localhost:6379
- `worker` — Celery worker (`dispatch`, `maintenance`, `default` queues)
- `beat` — Celery Beat scheduler

Check status:
```bash
curl http://localhost:8000/health
curl http://localhost:8000/ready
```

## Local Development (Without Docker for API/Worker)

```bash
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env

# Run migrations
alembic upgrade head

# Seed optional local admin + demo actors
python scripts/seed_data.py

# Terminal 1: API
uvicorn app.main:app --reload --port 8000

# Terminal 2: Celery worker
celery -A app.workers.celery_app:celery_app worker --loglevel=info --concurrency=4 -Q dispatch,maintenance,default

# Terminal 3: Celery beat
celery -A app.workers.celery_app:celery_app beat --loglevel=info --schedule=/tmp/celerybeat-schedule
```

## Mandatory API Endpoints

| Method | Path | Description |
|---|---|---|
| `POST` | `/api/auth/register` | Register `CUSTOMER`, `RESTAURANT`, or `RIDER` |
| `POST` | `/api/auth/login` | Login and receive Bearer JWT |
| `POST` | `/api/orders` | Create order (requires `Idempotency-Key` header) |
| `GET` | `/api/orders/{id}` | Retrieve authorized order details |
| `POST` | `/api/orders/{id}/status` | Transition status (`PLACED→ACCEPTED→READY→PICKED_UP→DELIVERED` / `CANCELLED`) |
| `GET` | `/api/orders/{id}/track` | Real-time SSE tracking stream |
| `POST` | `/api/riders/{id}/location` | High-frequency Redis GEO ping (no DB write per ping) |
| `GET` | `/api/riders/{id}/offers` | Active pending offers (`{"offers":[{"offer_id","order_id",...}]}`) |
| `POST` | `/api/riders/{id}/offers/{offerId}/accept` | Atomic, concurrency-safe offer acceptance |
| `POST` | `/api/riders/{id}/offers/{offerId}/reject` | Explicit offer rejection & re-dispatch |
| `POST` | `/api/payments/webhook` | Raw-body HMAC-SHA256 signed payment webhook |
| `POST` | `/api/support/ask` | Grounded AI support with read-only tools & fallback |
| `POST` | `/api/eval/actors` | Evaluation bootstrap hook (gated by `ENABLE_EVAL_ENDPOINTS=true`) |
| `GET` | `/api/admin/metrics` | Admin-only operational metrics & invariant checks |
| `GET` | `/health` | Process liveness probe |
| `GET` | `/ready` | DB, Redis, and worker heartbeat readiness probe |

Full schemas and examples: [`docs/API_CONTRACT.md`](docs/API_CONTRACT.md).

## Key cURL Examples

### Bootstrap Evaluation Actors
```bash
curl -X POST http://localhost:8000/api/eval/actors \
  -H "Content-Type: application/json" \
  -d '{"riders":5,"restaurants":1,"customers":2,"near":{"lat":22.5726,"lng":88.3639},"rider_capacity":2}'
```

### Send a Signed Payment Webhook
```bash
python scripts/mock_payment_webhook.py \
  --base-url http://localhost:8000 \
  --order-id <ORDER_ID> \
  --amount 499.00 \
  --secret whsec_aiopen_r2_test
```

### Subscribe to SSE Tracking
```bash
curl -N -H "Authorization: Bearer <CUSTOMER_TOKEN>" \
  http://localhost:8000/api/orders/<ORDER_ID>/track
```

### Ask Grounded AI Support
```bash
curl -X POST http://localhost:8000/api/support/ask \
  -H "Authorization: Bearer <CUSTOMER_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"order_id":"<ORDER_ID>","question":"Where is my order?"}'
```

## Testing & Simulator

```bash
# Run full Pytest suite (requires real PostgreSQL & Redis)
pytest -v

# End-to-end smoke test
python scripts/smoke_test.py --base-url http://localhost:8000

# G2 load simulator (100 riders, 300 orders, 120 seconds)
python scripts/simulator.py --base-url http://localhost:8000 --riders 100 --orders 300 --duration 120 --output simulator_report.json
```

## Live Deployment

- **Public Base URL:** `https://tomato-live-api-3gl0.onrender.com`
- **Swagger UI:** `https://tomato-live-api-3gl0.onrender.com/docs`
- **Readiness:** `https://tomato-live-api-3gl0.onrender.com/ready` (`database: ok`, `redis: ok`, `worker_heartbeat: ok`)
- **Live End-to-End Smoke Test:** **9/9 steps passed** against the public Render URL (`Neon PostgreSQL 16` + `Redis Cloud` + `Celery Worker & Beat`)

## Verified Local Results

Executed locally via Docker Compose against real **PostgreSQL 16**, **Redis 7**, **Celery Worker**, and **Celery Beat**:

- **End-to-End Smoke Test (`scripts/smoke_test.py`)**: **9/9 steps passed** (`database: ok`, `redis: ok`, `worker_heartbeat: ok`)
- **Automated Pytest Suite**: **22 passed in 10.74s** (5 unit, 10 integration, 7 concurrency tests)
- **G2 Stress Simulator (`100` riders, `300` orders, `120s` limit)**:
  - **300 / 300 orders created, paid, dispatched, picked up, and delivered** in **63.45s**
  - **5,383 / 5,384 requests succeeded (`99.98%`)**
  - **0 duplicate assignments**, **0 capacity violations**, **0 offer timeouts**
  - Dispatch+accept latency: avg **4.81s** | P50 **4.45s** | P95 **8.47s** | P99 **10.67s**
- **200-Order Default Scenario (`100` riders, `200` orders)**: **200 / 200 delivered in 31.67s**, **3,352 / 3,352 requests (`100.0%`)**, **0 failures**, P50 **2.95s**

Full breakdown, baseline comparison, and requirement traceability matrix: [`docs/TEST_REPORT.md`](docs/TEST_REPORT.md).

## Local Test Logins & Bootstrap

- **Automated / evaluator bootstrap:** `POST /api/eval/actors` (enabled when `ENABLE_EVAL_ENDPOINTS=true`) creates unique riders, restaurants, and customers with working JWT tokens and fresh online Redis locations.
- **Seeded local demo logins (`python scripts/seed_data.py`):**

| Role | Email | Password |
|---|---|---|
| `ADMIN` | `admin@tomato.test` | `AdminPass123!` |
| `RESTAURANT` | `restaurant@tomato.test` | `RestPass123!` |
| `RIDER` | `rider@tomato.test` | `RiderPass123!` |
| `CUSTOMER` | `customer@tomato.test` | `CustPass123!` |

*(For local development only. Production uses per-user bcrypt hashes and `JWT_SECRET` from environment variables; public registration strictly forbids `ADMIN`.)*

## AI Usage Log

- **Development assistance:** Used Google Antigravity (AI coding assistant) to accelerate scaffolding, FastAPI/SQLAlchemy/Celery implementation, Dockerfile/Render deployment setup, debugging live Docker/Render issues (Kombu/redis-py pin, auth caching for load throughput, `email-validator` `.local` fix, SSE test teardown), and documentation.
- **Verification & ownership:** Every requirement was executed and verified locally via Docker Compose (`pytest -v`: 22/22 passed; `simulator.py`: 300/300 delivered in 63.45s, 99.98% success, 0 DB duplicate/capacity violations) and live on Render (`smoke_test.py`: 9/9 passed).
- **Runtime AI inside app:** `POST /api/support/ask` uses read-only authorized tool calling with a configurable LLM provider (`LLM_PROVIDER`, `LLM_API_KEY`, `LLM_MODEL`) and falls back cleanly to deterministic tool-based answers when no API key is configured.

## Documentation

- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) — System design, ER diagram, lock ordering, outbox flow, bonus features
- [`docs/API_CONTRACT.md`](docs/API_CONTRACT.md) — Full endpoint contracts and security notes
- [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) — Render & Railway deployment guide
- [`docs/WALKTHROUGH.md`](docs/WALKTHROUGH.md) — Technical walkthrough & 16 interview Q&As
- [`docs/TEST_REPORT.md`](docs/TEST_REPORT.md) — Requirement traceability matrix & local verification commands

## Security Notes

- Public registration strictly blocks `ADMIN` accounts.
- `PAYMENT_WEBHOOK_SECRET` is read only from environment variables (set to `whsec_aiopen_r2_test` for Round 2 evaluation).
- **Disable `ENABLE_EVAL_ENDPOINTS=false` immediately after evaluation.**
- Logs redact sensitive fields (`password`, `token`, `authorization`, `secret`, `api_key`, `x-signature`).
- `.env` and local artifacts are excluded via `.gitignore`.
