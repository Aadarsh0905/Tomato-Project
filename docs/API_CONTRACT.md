# API Contract – Tomato Live

Interactive OpenAPI documentation is available at `/docs` and schema JSON at `/openapi.json`.

## Standard Error Envelope

All error responses return:
```json
{
  "error": {
    "code": "INVALID_STATE_TRANSITION",
    "message": "Transition from 'PLACED' to 'READY' is not allowed",
    "details": {}
  }
}
```

## Authentication Endpoints

- `POST /api/auth/register` — Public registration for `CUSTOMER`, `RESTAURANT`, or `RIDER` (`ADMIN` rejected with 422).
- `POST /api/auth/login` — Email/password login returning Bearer JWT.

## Mandatory Endpoints

### `POST /api/orders`
- Auth: `CUSTOMER` (or `ADMIN`)
- Required Header: `Idempotency-Key: <unique-key>`
- Request:
```json
{
  "restaurant_id": "...",
  "items": [{ "name": "Chicken Biryani", "quantity": 2, "unit_price": 249.50 }],
  "delivery_lat": 22.5820,
  "delivery_lng": 88.3720
}
```
- Note: Supports aliases `price`/`item_name`, `delivery_location`/`dropoff` (`{lat, lng}`). Client-supplied `total` is ignored; server computes total in integer paise.
- Response (`201 Created`, or `200 OK` on idempotent replay with `X-Idempotent-Replay: true`):
```json
{
  "id": "...",
  "status": "PLACED",
  "total": 499.0,
  "subtotal": 499.0,
  "delivery_fee": 0.0,
  "payment_status": "PENDING",
  "currency": "INR",
  "items": []
}
```

### `GET /api/orders/{id}`
- Auth: Owning `CUSTOMER`, owning `RESTAURANT`, assigned `RIDER`, or `ADMIN`.
- Returns full order object including `id`, `status`, `total`, `payment_status`, `eta_minutes`, `items`, `status_history`.

### `POST /api/orders/{id}/status`
- Auth: Role-dependent (`RESTAURANT`/`ADMIN` for `ACCEPTED`/`READY`, assigned `RIDER` for `PICKED_UP`/`DELIVERED`, policy-gated for `CANCELLED`).
- Request: `{"status": "READY", "reason": "optional"}` (aliases: `new_status`, `to_status`, `state`).

### `GET /api/orders/{id}/track`
- Auth: Owning `CUSTOMER`, owning `RESTAURANT`, assigned `RIDER`, or `ADMIN`.
- Response: `text/event-stream` (SSE) with immediate authoritative snapshot, subsequent `tracking` events on status/assignment/location/ETA changes, and `heartbeat` events.

### `POST /api/riders/{id}/location`
- Auth: Matching `RIDER` (or `ADMIN`).
- Request: `{"lat": 22.5726, "lng": 88.3639, "timestamp": 1700000000}` (`timestamp` optional).
- Writes atomically to Redis GEO + ZSET via Lua script (zero DB writes per ping). Rejects out-of-order stale timestamps.

### `GET /api/riders/{id}/offers`
- Auth: Matching `RIDER` (or `ADMIN`).
- Response:
```json
{
  "offers": [
    {
      "offer_id": "...",
      "order_id": "...",
      "status": "PENDING",
      "expires_at": "2026-12-26T10:00:30+00:00",
      "distance_km": 0.35
    }
  ]
}
```

### `POST /api/riders/{id}/offers/{offerId}/accept`
- Auth: Matching `RIDER` (or `ADMIN`).
- Returns `200 OK` on acceptance or idempotent replay, `410 Gone` if expired, `409 Conflict` if already assigned/cancelled/not ready, `403 Forbidden` if owned by another rider.

### `POST /api/riders/{id}/offers/{offerId}/reject`
- Auth: Matching `RIDER` (or `ADMIN`).
- Releases reserved capacity slot and triggers immediate re-dispatch.

### `POST /api/payments/webhook`
- Auth: HMAC-SHA256 signature header `X-Signature: t=<unix seconds>,v1=<hex>`.
- Signed input: `<timestamp>.<raw request body bytes>`.
- Secret env var: `PAYMENT_WEBHOOK_SECRET`.
- Rejects missing/malformed/invalid signatures and timestamps outside `WEBHOOK_TIMESTAMP_TOLERANCE_SECONDS` (default 300s) with `401`.
- Rejects conflicting event ID reuse with `409`; returns idempotent `200` on exact retry.

### `POST /api/support/ask`
- Auth: Authorized viewer for `order_id`.
- Request: `{"order_id": "...", "question": "Where is my order?"}`
- Response:
```json
{
  "answer": "Your order is ready and waiting for a rider.",
  "order_id": "...",
  "status": "READY",
  "eta_minutes": null,
  "delay_reason": "WAITING_FOR_RIDER",
  "sources": ["get_order_status", "get_order_eta", "classify_delay_reason", "get_rider_location", "get_order_timeline"],
  "mode": "fallback",
  "provider": null
}
```

### `POST /api/eval/actors`
- Enabled **only** when `ENABLE_EVAL_ENDPOINTS=true` (returns `404` otherwise).
- No authentication required during evaluation mode.
- **Security Warning:** Disable (`ENABLE_EVAL_ENDPOINTS=false`) immediately after evaluation, because it allows unauthenticated creation of actor accounts and JWT tokens.

## Operational Endpoints

- `GET /health` — Process liveness check.
- `GET /ready` — PostgreSQL, Redis, and worker heartbeat readiness check.
- `GET /api/admin/metrics` — `ADMIN`-only operational counts, latency percentiles, failure counters, and invariant checks.
