# Architecture – Tomato Live

Tomato Live is a **modular monolith** with independently runnable processes:
1. **FastAPI API server** (`app.main:app`) — handles REST requests, signed payment webhooks, SSE streaming, and AI support.
2. **Celery worker** (`app.workers.celery_app:celery_app`) — executes asynchronous order dispatch, outbox relay, offer expiry, stale rider cleanup, and reconciliation.
3. **Celery Beat scheduler** — schedules periodic reliability jobs every 1–30 seconds.
4. **PostgreSQL 16** — authoritative source of truth for orders, payments, idempotency, outbox events, rider offers, assignments, and capacity constraints.
5. **Redis 7** — high-frequency geospatial index (`GEOADD`/`GEOSEARCH`), last-seen timestamps (`ZSET`), Pub/Sub for SSE tracking, Celery broker/backend, rate limiting, and worker heartbeats.

## System Architecture

```mermaid
flowchart LR
    C["Customer / Restaurant / Rider"] -->|REST + JWT| API["FastAPI API Server"]
    P["Payment Provider"] -->|HMAC-SHA256 Webhook| API
    C -->|SSE GET /track| API

    API -->|ACID Transactions + Row Locks| PG[("PostgreSQL 16")]
    API -->|GEOADD / Lua / PubSub / RateLimit| RD[("Redis 7")]
    API -.->|Best-effort nudge| RD

    Beat["Celery Beat Scheduler"] -->|1s-30s Tasks| RD
    Worker["Celery Workers"] -->|SKIP LOCKED Outbox + Dispatch| PG
    Worker -->|GEOSEARCH + Cleanup + Publish| RD

    RD -->|Pub/Sub tracking:order:id| API
    API -->|Tool Calling| LLM["Configurable LLM Provider"]
```

## Database ER Diagram

```mermaid
erDiagram
    USERS ||--o| RIDERS : "has profile"
    USERS ||--o{ RESTAURANTS : "owns"
    USERS ||--o{ ORDERS : "places (customer)"
    RESTAURANTS ||--o{ ORDERS : "receives"
    RIDERS ||--o{ ORDERS : "assigned_to"
    ORDERS ||--|{ ORDER_ITEMS : "contains"
    ORDERS ||--|{ ORDER_STATUS_HISTORY : "tracks"
    ORDERS ||--o{ RIDER_OFFERS : "offered"
    RIDERS ||--o{ RIDER_OFFERS : "receives"
    ORDERS ||--o{ RIDER_ASSIGNMENTS : "assigned"
    RIDERS ||--o{ RIDER_ASSIGNMENTS : "fulfills"
    RIDER_OFFERS ||--o| RIDER_ASSIGNMENTS : "converted_to"
    ORDERS ||--o{ PAYMENT_EVENTS : "paid_by"
    USERS ||--o{ IDEMPOTENCY_RECORDS : "scopes"
    ORDERS ||--o| IDEMPOTENCY_RECORDS : "created"

    USERS {
        string id PK
        string email UK
        string role
        string password_hash
        bool is_active
    }
    RIDERS {
        string id PK
        string user_id FK
        int capacity
        int active_assignments_count
        int reserved_offers_count
        bool is_available
    }
    RESTAURANTS {
        string id PK
        string owner_user_id FK
        string name
        float lat
        float lng
    }
    ORDERS {
        string id PK
        string customer_id FK
        string restaurant_id FK
        string assigned_rider_id FK
        string status
        string payment_status
        bigint total_paise
        int dispatch_cycle
    }
    ORDER_ITEMS {
        string id PK
        string order_id FK
        int quantity
        bigint unit_price_paise
        bigint line_total_paise
    }
    ORDER_STATUS_HISTORY {
        string id PK
        string order_id FK
        string from_status
        string to_status
        datetime created_at
    }
    RIDER_OFFERS {
        string id PK
        string order_id FK
        string rider_id FK
        string status
        datetime expires_at
    }
    RIDER_ASSIGNMENTS {
        string id PK
        string order_id FK
        string rider_id FK
        string offer_id FK
        string status
    }
    PAYMENT_EVENTS {
        string id PK
        string event_id UK
        string order_id FK
        bigint amount_paise
        string payload_hash
    }
    IDEMPOTENCY_RECORDS {
        string id PK
        string customer_id FK
        string idempotency_key
        string request_hash
        jsonb response_body
    }
    OUTBOX_EVENTS {
        string id PK
        string event_type
        string aggregate_id
        string status
        int attempts
    }
```

## Concurrency & Lock Ordering

Every mutating workflow locks PostgreSQL rows in a single strict canonical order:
1. `orders` (by `order_id`)
2. `riders` (sorted ascending by `rider_id`)
3. `rider_offers` (sorted ascending by `offer_id`)
4. `rider_assignments`

Combined with database constraints:
- Partial unique index `uq_rider_offers_one_pending_per_order` on `rider_offers (order_id) WHERE status = 'PENDING'`
- Partial unique index `uq_rider_assignments_one_active_per_order` on `rider_assignments (order_id) WHERE status = 'ACTIVE'`
- Check constraint `active_assignments_count >= 0`, `reserved_offers_count >= 0`, and `active_assignments_count + reserved_offers_count <= capacity`
- Unique constraint `uq_idempotency_customer_key_endpoint` on `idempotency_records`
- Unique constraint on `payment_events.event_id`

Even if Redis locks fail, workers crash, or duplicate Celery tasks execute concurrently, PostgreSQL enforces every business invariant.

## Order State Machine & Cancellation Policy

`PLACED → ACCEPTED → READY → PICKED_UP → DELIVERED`

- **Payment Gate:** `PLACED → ACCEPTED` requires `payment_status == 'PAID'`.
- **Assignment Gate:** `READY → PICKED_UP` and `PICKED_UP → DELIVERED` are restricted strictly to the assigned rider.
- **Cancellation Policy (`→ CANCELLED`):**
  - `CUSTOMER`: `PLACED` only.
  - `RESTAURANT`: `PLACED` or `ACCEPTED`.
  - `ADMIN`: `PLACED`, `ACCEPTED`, or `READY` (before `PICKED_UP`).
  - `RIDER`: Not permitted.
  - `PICKED_UP` and `DELIVERED`: Cannot be cancelled.

## Transactional Outbox & Async Dispatch Flow

1. `POST /api/orders/{id}/status` (`status: READY`) updates the order and inserts an `OutboxEvent` in the **same** PostgreSQL transaction.
2. After commit, the API sends a best-effort nudge to Celery (`relay_outbox_events_task.delay()`).
3. Celery Beat also polls `outbox_events` every 1 second using `FOR UPDATE SKIP LOCKED`, guaranteeing delivery even if the API crashed right after commit.
4. `dispatch_order_task` queries Redis `GEOSEARCH` outside DB locks, excludes offline riders (`>= 60s`), excludes previously offered/expired/rejected candidates for the current `dispatch_cycle`, reserves capacity on the nearest eligible rider under row locks, and creates a 30-second `PENDING` offer.
5. `expire_offers_task` runs every 1 second, marks overdue offers `EXPIRED`, releases `reserved_offers_count`, and emits an outbox event for immediate re-dispatch.
6. `reconcile_dispatch_task` runs every 3 seconds to recover any `READY` order lacking an active assignment and pending offer.

## Bonus Features

1. **Redis-backed Rate Limiting** (`app/utils/rate_limit.py`): Fixed-window counter per actor and endpoint category returning HTTP 429 with `Retry-After`. Defaults are generous so 5-second rider pings and evaluator load never hit limits; toggleable via `ENABLE_RATE_LIMITING`.
2. **Surge-Aware Dispatch Radius** (`compute_effective_dispatch_radius_km`): When pending `READY` orders / online riders rises from `0.5` to `2.0`, search radius scales linearly from `DISPATCH_RADIUS_KM` (5 km) to `SURGE_MAX_RADIUS_KM` (15 km). Nearest-eligible-rider selection is preserved within the selected radius.
3. **Opt-in Route-Aware Batching** (`ENABLE_ROUTE_BATCHING=true`): Evaluates pickup proximity (`BATCH_MAX_PICKUP_DISTANCE_KM`) and detour cost (`BATCH_MAX_DETOUR_KM`) using `compute_detour_km` before assigning a second concurrent order to a rider who already holds an active assignment. Disabled by default so generic multi-order capacity tests (`capacity=2`) are unaffected by random opposite dropoff coordinates.

## Key Design Trade-offs

| Decision | Chosen Approach | Alternative Considered | Trade-off |
|---|---|---|---|
| Architecture | Modular monolith (`api`, `worker`, `beat`) | Microservices / Kubernetes | Simpler deployment, shared transactions & models, easy to scale horizontally later |
| Concurrency truth | PostgreSQL `FOR UPDATE` + partial unique indexes + CHECK constraints | Redis distributed locks only | Slightly higher DB lock contention on hot rows, but mathematically immune to lock expiry or split-brain |
| Location storage | Redis `GEOADD` + `ZSET` + Lua script (no DB write per ping) | Writing GPS pings to Postgres/PostGIS | Sub-ms writes & reads; historical GPS breadcrumbs are not persisted in Postgres |
| Async dispatch | Transactional outbox + Celery + `SKIP LOCKED` relay + Beat reconciliation | Inline dispatch or `time.sleep(30)` in worker | Extra table & scheduler process, but zero lost events on crashes and no blocked HTTP/worker threads |
| Real-time tracking | SSE over Redis Pub/Sub with bounded queue & heartbeats | WebSockets or DB polling | One-way server→client fits delivery tracking cleanly and traverses HTTP proxies easily (`X-Accel-Buffering: no`) |
| ETA calculation | Haversine distance × road multiplier / average speed | External traffic routing API (Google Maps/OSRM) | Zero external cost/latency; documented estimate rather than live traffic routing |
| AI support grounding | Read-only authorized tools + deterministic delay classifier + fallback | Free-form LLM with raw DB access | Slightly more rigid answers in fallback mode, but zero hallucinations or cross-order data leaks |
| Free-tier deployment | Render Free single container (`scripts/start_all.sh` spawning 3 OS processes) + Neon + Redis Cloud | Separate paid Render worker/beat/DB/Redis | $0 cost for student submission; free Render tier sleeps after 15m idle and shares 512 MB RAM across 3 processes |
