# Test & Verification Report – Tomato Live

## Verification Summary (Locally Executed via Docker Compose)

All mandatory backend requirements were executed locally against **real PostgreSQL 16**, **Redis 7**, **FastAPI**, **Celery Worker**, and **Celery Beat** running in Docker Compose (WSL2 / Python 3.12.16).

- **End-to-End Smoke Test (`scripts/smoke_test.py`)**: **PASSED (9/9 steps)** — `database: ok`, `redis: ok`, `worker_heartbeat: ok`, actor bootstrap, order creation, idempotency replay, payment gate (`409`), HMAC-SHA256 webhook, async Celery dispatch offer, offer acceptance, `PICKED_UP → DELIVERED`, grounded AI support (`fallback`, ETA `7.5` min).
- **Automated Pytest Suite (`pytest`)**: **22 passed in 10.74s** (0 failed, 0 warnings) against real PostgreSQL 16 & Redis 7:
  - `tests/concurrency/test_concurrency.py` — **7 passed** (concurrent idempotency, concurrent dispatch, rider capacity enforcement, customer cancel vs accept, admin cancel vs accept, accept vs expiry, concurrent webhook delivery)
  - `tests/integration/test_auth_and_eval.py` — **4 passed** (register/login/admin blocked, invalid/expired JWT, RBAC/ownership, disabled eval hook `404`)
  - `tests/integration/test_dispatch_and_tracking.py` — **3 passed** (nearest rider & offline exclusion, offer expiry & reassignment, SSE snapshot + live Redis Pub/Sub event + auth `403`)
  - `tests/integration/test_orders_payments_support.py` — **3 passed** (order lifecycle/idempotency/cancellation/admin metrics, webhook HMAC security/replay/conflict/amount, grounded AI support & prompt injection defense)
  - `tests/unit/test_core_unit.py` — **5 passed** (Haversine & ETA, detour calculation, integer-paise & coordinate helpers, signature parsing/HMAC, deterministic delay classifier)
- **PostgreSQL Invariant Verification (under heavy saturation & timeouts)**:
  - `duplicate_active_assignments`: **`0`**
  - `db_capacity_violations`: **`0`**

## Simulator Benchmark Results (Actual Measured Runs)

All runs executed `scripts/simulator.py` via real public HTTP endpoints against Docker Compose (`api` with `--workers 2`, `worker` with `--concurrency=6`, `beat`, PostgreSQL 16, Redis 7).

| Metric | 100 Riders / 200 Orders (Baseline, 1 worker) | 100 Riders / 200 Orders (Optimized, 2 workers) | **100 Riders / 300 Orders (G2 Stress Test)** |
|---|---:|---:|---:|
| Orders Created | 234 / 300* | 200 / 200 | **300 / 300** |
| Orders Paid | 209* | 200 / 200 | **300 / 300** |
| Orders Dispatched | 151* | 200 / 200 | **300 / 300** |
| Orders Picked Up | 106* | 200 / 200 | **300 / 300** |
| Orders Delivered | 79* | 200 / 200 | **300 / 300** |
| Total Requests | 4,342 | 3,352 | **5,384** |
| Failed Requests | 812 | **0** | **1** (`ReadError`) |
| Request Success Rate | 81.3% | **100.0%** | **99.98%** |
| Duplicate Assignments (DB) | **0** | **0** | **0** |
| Capacity Violations (DB) | **0** | **0** | **0** |
| Offer Timeouts | 0 | 0 | **0** |
| Execution Time (Target: ≤ 120s) | 226.48s | **31.67s** | **63.45s** |
| Dispatch+Accept Latency (Avg) | 28,037.47 ms | 3,244.41 ms | **4,809.16 ms** |
| Dispatch+Accept Latency (P50) | 6,786.66 ms | 2,952.06 ms | **4,445.44 ms** |
| Dispatch+Accept Latency (P95) | 102,165.31 ms | 6,301.74 ms | **8,469.54 ms** |
| Dispatch+Accept Latency (P99) | 107,197.24 ms | 7,229.25 ms | **10,672.61 ms** |

*\*Initial baseline run targeted 300 orders on a single `uvicorn` worker without Redis auth caching; bottlenecks were identified and fixed via `get_current_actor_fast` (zero-DB GPS ping auth), 60s Redis auth cache, `--workers 2`, and Celery `--concurrency=6`. Note that in an intermediate 200-order run after restart, 13 leftover `READY` orders from the interrupted baseline run were automatically recovered and delivered (`213/200`), confirming live `reconcile_dispatch_task` recovery.*

*\*Measured dispatch latency includes client-side offer polling jitter (`0.9–1.3s`) and offer acceptance HTTP round-trip, not only server-side `READY → offer created` time.*

## Requirement Traceability Matrix

| Req | Feature | Implementation Files | Tests | Status |
|---|---|---|---|---|
| M1 | JWT auth, RBAC, ownership, error envelope, admin reg blocked | `app/utils/security.py`, `app/dependencies.py`, `app/api/auth.py`, `app/exceptions.py` | `test_auth_and_eval.py`, live `smoke_test.py` | **Live Verified** |
| M2 | Order state machine, payment gate, cancellation policy, server totals, DB idempotency | `app/services/order_service.py`, `app/api/orders.py`, `app/models/orders.py`, `app/models/events.py` | `test_orders_payments_support.py`, `test_concurrency.py`, live `smoke_test.py` | **Live Verified** |
| M3 | High-freq Redis GEO + Lua atomic update + 60s offline + stale cleanup | `app/services/location_service.py`, `app/api/riders.py`, `app/workers/maintenance_tasks.py` | `test_dispatch_and_tracking.py`, `simulator.py`, live `smoke_test.py` | **Live Verified** |
| M4 | Transactional outbox, async Celery dispatch, 30s offer expiry, strict lock order, partial unique indexes, recovery | `app/services/dispatch_service.py`, `app/models/dispatch.py`, `app/workers/*` | `test_dispatch_and_tracking.py`, `test_concurrency.py`, live `smoke_test.py`, `simulator.py` | **Live Verified** |
| M5 | SSE tracking via Redis Pub/Sub, snapshot, heartbeats, disconnect cleanup, Haversine ETA | `app/services/tracking_service.py`, `app/services/eta_service.py`, `app/api/tracking.py` | `test_core_unit.py`, `test_dispatch_and_tracking.py` | **Locally Verified** |
| M6 | Raw-body HMAC-SHA256 webhook, replay/tolerance/conflict/amount checks | `app/services/payment_service.py`, `app/api/payments.py`, `scripts/mock_payment_webhook.py` | `test_core_unit.py`, `test_orders_payments_support.py`, `test_concurrency.py`, live `smoke_test.py` | **Live Verified** |
| M7 | Grounded AI support with read-only authorized tools, LLM tool calling, deterministic delay classifier & fallback | `app/services/support_service.py`, `app/services/delay_classifier.py`, `app/api/support.py` | `test_core_unit.py`, `test_orders_payments_support.py`, live `smoke_test.py` | **Fallback Live Verified** (Live LLM pending API key) |
| G1 | Exact evaluator hooks (`POST /api/eval/actors`, `GET /api/riders/{id}/offers`) | `app/api/eval.py`, `app/services/auth_service.py`, `app/api/riders.py` | `test_auth_and_eval.py`, `test_dispatch_and_tracking.py`, live `smoke_test.py` | **Live Verified** |
| G2 | Async HTTPX load simulator (`100` riders, `300` orders, `120s`) | `scripts/simulator.py` | Executed locally (`300/300` delivered in `63.45s`, `99.98%` success, `0` dup/capacity violations) | **Locally Verified** |
| Ops | Health, readiness, admin metrics, structured JSON logs, correlation IDs, Docker, CI, Render/Railway | `app/main.py`, `app/api/admin.py`, `Dockerfile`, `docker-compose.yml`, `.github/workflows/ci.yml`, `render.yaml`, `railway.json` | live `/ready` & `smoke_test.py`, `test_orders_payments_support.py` | **Live Verified** |
| Bonus 1 | Redis-backed rate limiting with `Retry-After` (429) | `app/utils/rate_limit.py` | Implemented (disabled in pytest/default generous limits) | **Implemented** |
| Bonus 2 | Surge-aware dispatch radius expansion | `app/services/dispatch_service.py` | Exercised during simulator runs | **Locally Verified** |
| Bonus 3 | Opt-in route-aware order batching (`ENABLE_ROUTE_BATCHING`) | `app/services/eta_service.py`, `app/services/dispatch_service.py` | `test_core_unit.py` (`test_detour_calculation`) | **Unit Verified (opt-in)** |

## Fixes Discovered & Applied During Live Testing

1. **Host Redis Port Conflict**: Updated `docker-compose.yml` to map `${REDIS_HOST_PORT:-6380}:6379` while keeping internal Docker networking on `redis:6379`.
2. **Celery / Kombu / redis-py Version Mismatch**: Pinned `kombu==5.4.2` alongside `celery==5.4.0` and `redis==5.2.1` after catching `kombu.exceptions.VersionMismatch`.
3. **High-Load Throughput Optimization**: Added `get_current_actor_fast` (zero-DB JWT auth for `POST /api/riders/{id}/location`), 60s Redis active-user cache, JWT `restaurant_ids` reuse, `uvicorn --workers 2`, Celery `--concurrency=6`, and tuned SQLAlchemy pool sizes (`12+15` API, `10+10` worker) — improving 200-order success rate from `81.3%` to `100.0%` and enabling 300/300 delivery in `63.45s`.
4. **RFC-Valid Test/Seed Emails**: Replaced `.local` with `@example.com` / `@tomato.test` after `email-validator` rejected `.local` domains on `EmailStr`.
5. **Loop-Aware Async Redis Pooling & SSE Test**: Updated `get_async_redis_client()` to rebind pools safely across event loops (rebuild `api` image when convenient; note the last `docker compose build api` hit a transient Docker Hub credential lookup error), and updated `test_sse_tracking_initial_snapshot_and_auth` to test snapshot, live Pub/Sub delivery, auth `403`, and clean teardown without hanging Starlette's synchronous `TestClient.stream()`.

## Live Public Deployment Verification ($0 Free Tier)

- **Public URL:** `https://tomato-live-api-3gl0.onrender.com`
- **Swagger UI:** `https://tomato-live-api-3gl0.onrender.com/docs`
- **Stack:** Render Free Web Service (`scripts/start_all.sh` running API + Celery worker + Celery beat) + Neon PostgreSQL 16 + Redis Cloud Free
- **Readiness (`GET /ready`):** `{"status":"ready","checks":{"database":"ok","redis":"ok","worker_heartbeat":"ok"}}`
- **Live End-to-End Smoke Test (`scripts/smoke_test.py --base-url https://tomato-live-api-3gl0.onrender.com`):** **PASSED (9/9 steps)**:
  - `[1/9]` `/health` & `/ready`: `{'database': 'ok', 'redis': 'ok', 'worker_heartbeat': 'ok'}`
  - `[2/9]` `POST /api/eval/actors` succeeded
  - `[3/9]` `POST /api/orders` created order `75c618ae-f57a-46e9-9e8d-c6ec3fd3f72f`, `total=499.0`
  - `[4/9]` Idempotent replay verified
  - `[5/9]` Restaurant acceptance blocked before payment (`409`)
  - `[6/9]` Signed HMAC-SHA256 payment webhook succeeded
  - `[7/9]` `ACCEPTED → READY` triggered async dispatch
  - `[8/9]` Rider `bfa3516b-861f-4177-8f43-9501aebe8bc6` received & accepted offer `b3533883-d1e9-4bce-84fb-9a70dd3c21d1`
  - `[9/9]` `PICKED_UP → DELIVERED` & grounded AI support (`mode: fallback`, ETA `7.5` minutes)
  - `SUCCESS: Full end-to-end smoke test passed!`

## Remaining Steps Before/After Evaluation

1. *(Optional before evaluation)* Add a free Google AI Studio (`LLM_PROVIDER=gemini`) or Groq (`LLM_PROVIDER=groq`) API key on Render to enable `"mode": "llm"` tool calling instead of deterministic fallback.
2. *(Before evaluation)* Warm the free Render instance with `GET /health` so it is awake when automated tests run.
3. *(After evaluation)* Set `ENABLE_EVAL_ENDPOINTS=false` on Render and rotate the Neon DB password, Redis Cloud password, and `JWT_SECRET`.
