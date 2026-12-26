# Technical Walkthrough & Interview Defense Guide

This guide explains the key files and answers all 16 core technical questions clearly so you can defend every design decision in a 20-minute walkthrough.

## Key Files to Walk Through

| Area | File | Purpose |
|---|---|---|
| Entrypoint & Lifecycle | `app/main.py` | FastAPI app, middleware (correlation ID), `/health`, `/ready`, routers |
| Models & Constraints | `app/models/dispatch.py`, `app/models/actors.py` | Partial unique indexes & capacity CHECK constraints |
| Order State Machine & Outbox | `app/services/order_service.py` | Idempotency, payment gate, cancellation policy, transactional outbox |
| High-Freq Location | `app/services/location_service.py` | Atomic Lua script (`GEOADD` + `ZADD`), 60s cutoff, cleanup |
| Async Dispatch Engine | `app/services/dispatch_service.py` | Strict lock ordering, offer lifecycle, expiry, reconciliation |
| Payments Webhook | `app/services/payment_service.py` | Raw-body HMAC-SHA256 verification, replay/conflict protection |
| Real-Time Tracking | `app/services/tracking_service.py` | Redis Pub/Sub → SSE streaming with bounded queue & heartbeats |
| AI Support | `app/services/support_service.py` | Authorized read-only tools, LLM tool calling, deterministic fallback |
| Workers & Beat | `app/workers/celery_app.py`, `dispatch_tasks.py`, `maintenance_tasks.py` | Async execution & periodic recovery |

---

## Interview Questions & Simple, Defensible Answers

### 1. How do you prevent double assignment?
Two layers: (1) **Row-level locking**: both dispatch and acceptance lock the `Order` row (`SELECT ... FOR UPDATE`) before reading or creating an assignment. (2) **PostgreSQL partial unique index**: `uq_rider_assignments_one_active_per_order` on `rider_assignments (order_id) WHERE status = 'ACTIVE'`. Even if application code had a bug, the database physically rejects a second active assignment.

### 2. How do you prevent rider capacity violations?
We track `active_assignments_count` and `reserved_offers_count` on the `riders` row. Under a row lock, dispatch increments `reserved_offers_count` only if `active + reserved < capacity`. Acceptance moves 1 from `reserved` to `active`. A PostgreSQL `CHECK` constraint enforces `active_assignments_count + reserved_offers_count <= capacity` and both `>= 0`. A periodic task (`reconcile_rider_counters_task`) audits and repairs any drift.

### 3. What happens when a rider accepts after 30 seconds?
`accept_offer` checks authoritative PostgreSQL clock time (`clock_timestamp()`) against `offer.expires_at`. If `expires_at <= now` (even if the 1-second Beat sweeper hasn't run yet), `accept_offer` marks the offer `EXPIRED`, decrements `reserved_offers_count`, enqueues a re-dispatch outbox event, commits, and returns **HTTP 410 Gone**.

### 4. What happens if acceptance and expiry occur simultaneously?
Both `accept_offer` and `expire_overdue_offers` acquire the exact same row locks in the exact same order: **`Order → Rider → RiderOffer`**. PostgreSQL serializes them:
- If expiry acquires the lock first, acceptance sees `status == EXPIRED` and returns `410 Gone`.
- If acceptance acquires the lock first, it still checks `expires_at <= clock_timestamp()`—if expired, it expires the offer and returns `410 Gone`; if valid, it converts it to `ACCEPTED` and expiry skips it. Both can never win.

### 5. Why use PostgreSQL row-level locking?
Redis distributed locks are great optimizations, but they can expire during GC pauses or fail over during network splits. PostgreSQL ACID transactions with `FOR UPDATE` row locks and unique/CHECK constraints are the authoritative source of truth that guarantees invariants even under crashes or retries.

### 6. Why use Redis GEO?
Nearest-neighbor queries over hundreds or thousands of moving riders every few seconds need sub-millisecond geospatial lookup. Redis `GEOSEARCH` computes great-circle radius searches sorted by distance in memory without burdening PostgreSQL with PostGIS writes every 5 seconds.

### 7. How do location writes scale?
Riders ping every 5 seconds. Each ping executes a single atomic Lua script on Redis (`GEOADD riders:geo`, `ZADD riders:last_seen`, `HSET riders:meta:{id}` with out-of-order `client_ts` protection). **Zero PostgreSQL reads or writes** happen on the ping path. Active order tracking metadata is cached in Redis so SSE location events fan out via Pub/Sub directly.

### 8. Why is dispatch asynchronous?
Dispatch involves Redis queries, retry backoff, multi-row locking, and waiting up to 30 seconds for rider responses. Running it inline inside `POST /api/orders/{id}/status` would block HTTP workers, couple restaurant API latency to rider availability, and break under bursts. Async Celery workers keep the HTTP transition fast and resilient.

### 9. How does the transactional outbox work?
When an order becomes `READY`, we update `orders.status = READY` and insert a row into `outbox_events` in the **same database transaction**. This solves the dual-write problem: the event cannot be lost if the API crashes before talking to Redis/Celery. A relay worker polls pending rows with `FOR UPDATE SKIP LOCKED` and publishes tasks to Celery, marking them `PUBLISHED`.

### 10. What happens when a worker crashes?
Because Celery is configured with `task_acks_late=True` and `task_reject_on_worker_lost=True`, unacknowledged tasks are redelivered. Even if a task is permanently dropped, `reconcile_dispatch_task` runs every 3 seconds, finds any `READY` order with no active assignment and no pending offer, and re-enqueues dispatch safely (partial unique index prevents duplicate offers).

### 11. How do you prevent duplicate payment processing?
Every webhook carries a unique `id` stored in `payment_events.event_id` with a PostgreSQL `UNIQUE` constraint, alongside a SHA-256 `payload_hash`. Concurrent identical webhooks serialize on the `UNIQUE` constraint: exact retries return idempotent `200 OK` without modifying `paid_at` again, while reusing an `event_id` with a different payload returns `409 Conflict`.

### 12. Why verify the raw webhook body?
JSON parsers normalize whitespace, key ordering, and float formatting (e.g., `499.00` vs `499.0`). Re-serializing parsed JSON would produce a different byte sequence and break HMAC verification (or worse, let attackers smuggle differences). We read `await request.body()` directly and verify HMAC-SHA256 over `<timestamp>.<raw_bytes>` using `hmac.compare_digest`.

### 13. How does SSE work?
`GET /api/orders/{id}/track` returns `StreamingResponse` with `text/event-stream`. It immediately sends an authoritative snapshot from PostgreSQL/Redis, subscribes to Redis Pub/Sub channel `tracking:order:{order_id}`, pushes updates into a bounded `asyncio.Queue`, sends periodic `heartbeat` events, sets `X-Accel-Buffering: no`, and cleanly unsubscribes on client disconnect.

### 14. How is ETA calculated?
Using Haversine great-circle distance multiplied by `ROAD_DISTANCE_MULTIPLIER` (1.25), divided by `AVERAGE_RIDER_SPEED_KMH` (20 km/h):
- Before pickup (`READY`): `(rider→restaurant + restaurant→customer)` + `PICKUP_BUFFER_MINUTES` (4 min).
- After pickup (`PICKED_UP`): `rider→customer`.
- `DELIVERED`: `0.0`.
- Missing/offline rider location: `null` (never fabricated).
It is clearly documented as a distance-based estimate, not live traffic routing.

### 15. How does AI support prevent hallucinations?
1. Strictly read-only, authorization-checked tool functions (`get_order_status`, `get_rider_location`, `get_order_eta`, `get_order_timeline`, `classify_delay_reason`).
2. Each tool verifies `order_id == authorized_order_id` to stop cross-order prompt injection.
3. The LLM runs at `temperature: 0.0` and must cite tool outputs; if it tries to answer without calling tools (or fails/times out), we fall back to deterministic tool-generated answers.
4. Delay classification is 100% deterministic from timestamps and Redis online status — never inventing weather or traffic.

### 16. How would you scale this system to multiple cities?
Shard Redis GEO keys (`riders:geo:{city_id}`), last-seen sets, and Celery queues per city/region. Partition PostgreSQL high-growth tables (`orders`, `order_status_history`, `rider_offers`, `outbox_events`) by time and/or `city_id`. Add read replicas for analytics/support reads, scale stateless FastAPI instances behind a load balancer (SSE already works horizontally via Redis Pub/Sub), and run city-scoped Celery worker pools.
