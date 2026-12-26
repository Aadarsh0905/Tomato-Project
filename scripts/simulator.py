"""
Asynchronous Load Simulator for Tomato Live (G2).

Exercises the REAL public HTTP API endpoints (never touches PostgreSQL or Redis directly):
- Bootstraps riders, restaurants, customers via POST /api/eval/actors
- Sends rider GPS location pings every 5 seconds
- Creates orders with Idempotency-Key
- Sends HMAC-SHA256 signed payment webhooks
- Transitions orders ACCEPTED -> READY (async Celery dispatch)
- Polls rider offers, accepts atomically, moves rider toward dropoff, marks PICKED_UP -> DELIVERED
- Measures dispatch latency (P50, P95, P99), success rates, offer timeouts, and invariant violations

Usage:
    python scripts/simulator.py --base-url http://localhost:8000 --riders 100 --orders 300 --duration 120
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import json
import os
import random
import statistics
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional

import httpx


def sign_webhook(secret: str, ts: int, raw: bytes) -> str:
    digest = hmac.new(secret.encode("utf-8"), f"{ts}.".encode("utf-8") + raw, hashlib.sha256).hexdigest()
    return f"t={ts},v1={digest}"


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    idx = min(len(s) - 1, max(0, int(round((p / 100.0) * (len(s) - 1)))))
    return round(s[idx], 2)


@dataclass
class SimMetrics:
    orders_created: int = 0
    orders_paid: int = 0
    orders_accepted: int = 0
    orders_ready: int = 0
    orders_dispatched: int = 0
    orders_picked_up: int = 0
    orders_delivered: int = 0
    offer_timeouts: int = 0
    total_requests: int = 0
    failed_requests: int = 0
    duplicate_assignments: int = 0
    capacity_violations: int = 0
    dispatch_latencies_ms: list[float] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    order_assignments: dict[str, str] = field(default_factory=dict)
    rider_active_orders: dict[str, set[str]] = field(default_factory=dict)
    order_ready_ts: dict[str, float] = field(default_factory=dict)
    order_meta: dict[str, dict[str, Any]] = field(default_factory=dict)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def record_request(self, ok: bool, err: Optional[str] = None) -> None:
        async with self.lock:
            self.total_requests += 1
            if not ok:
                self.failed_requests += 1
                if err and len(self.errors) < 50:
                    self.errors.append(err)


async def rider_loop(
    client: httpx.AsyncClient,
    rider: dict[str, Any],
    base_lat: float,
    base_lng: float,
    stop_event: asyncio.Event,
    metrics: SimMetrics,
) -> None:
    rider_id = rider["id"]
    token = rider["token"]
    capacity = int(rider.get("capacity", 2))
    headers = {"Authorization": f"Bearer {token}"}

    lat = base_lat + random.uniform(-0.01, 0.01)
    lng = base_lng + random.uniform(-0.01, 0.01)
    # Initial jitter prevents all 100 riders from stampeding simultaneously
    await asyncio.sleep(random.uniform(0.0, 1.0))
    last_ping_ts = 0.0

    async with metrics.lock:
        metrics.rider_active_orders.setdefault(rider_id, set())

    while not stop_event.is_set():
        now = time.monotonic()
        # Ping every 5 seconds
        if now - last_ping_ts >= 5.0:
            lat += random.uniform(-0.0008, 0.0008)
            lng += random.uniform(-0.0008, 0.0008)
            try:
                resp = await client.post(
                    f"/api/riders/{rider_id}/location",
                    json={"lat": round(lat, 6), "lng": round(lng, 6), "timestamp": time.time()},
                    headers=headers,
                )
                await metrics.record_request(resp.status_code == 200, f"loc:{resp.status_code}")
            except Exception as exc:
                await metrics.record_request(False, f"loc_exc:{type(exc).__name__}:{exc}")
            last_ping_ts = now

        # Poll pending offers
        try:
            off_resp = await client.get(f"/api/riders/{rider_id}/offers", headers=headers)
            ok = off_resp.status_code == 200
            await metrics.record_request(ok, f"offers:{off_resp.status_code}")
            if ok:
                offers = off_resp.json().get("offers", [])
                for off in offers:
                    offer_id = off["offer_id"]
                    order_id = off["order_id"]
                    acc_resp = await client.post(
                        f"/api/riders/{rider_id}/offers/{offer_id}/accept",
                        headers=headers,
                    )
                    if acc_resp.status_code == 200:
                        await metrics.record_request(True)
                        acc_ts = time.monotonic()
                        async with metrics.lock:
                            prev = metrics.order_assignments.get(order_id)
                            if prev and prev != rider_id:
                                metrics.duplicate_assignments += 1
                            metrics.order_assignments[order_id] = rider_id
                            metrics.rider_active_orders[rider_id].add(order_id)
                            if len(metrics.rider_active_orders[rider_id]) > capacity:
                                metrics.capacity_violations += 1
                            metrics.orders_dispatched += 1
                            ready_ts = metrics.order_ready_ts.get(order_id)
                            if ready_ts:
                                metrics.dispatch_latencies_ms.append((acc_ts - ready_ts) * 1000.0)
                        # Progress PICKED_UP -> DELIVERED asynchronously
                        asyncio.create_task(
                            complete_delivery(client, rider_id, token, order_id, metrics)
                        )
                    elif acc_resp.status_code == 410:
                        await metrics.record_request(True)
                        async with metrics.lock:
                            metrics.offer_timeouts += 1
                    else:
                        await metrics.record_request(False, f"accept:{acc_resp.status_code}")
        except Exception as exc:
            await metrics.record_request(False, f"poll_exc:{type(exc).__name__}:{exc}")

        await asyncio.sleep(random.uniform(0.9, 1.3))


async def complete_delivery(
    client: httpx.AsyncClient,
    rider_id: str,
    token: str,
    order_id: str,
    metrics: SimMetrics,
) -> None:
    headers = {"Authorization": f"Bearer {token}"}
    await asyncio.sleep(random.uniform(0.3, 1.0))
    try:
        pu = await client.post(
            f"/api/orders/{order_id}/status",
            json={"status": "PICKED_UP"},
            headers=headers,
        )
        ok_pu = pu.status_code == 200
        await metrics.record_request(ok_pu, f"pickup:{pu.status_code}")
        if not ok_pu:
            return
        async with metrics.lock:
            metrics.orders_picked_up += 1

        await asyncio.sleep(random.uniform(0.5, 1.5))
        dl = await client.post(
            f"/api/orders/{order_id}/status",
            json={"status": "DELIVERED"},
            headers=headers,
        )
        ok_dl = dl.status_code == 200
        await metrics.record_request(ok_dl, f"deliver:{dl.status_code}")
        if ok_dl:
            async with metrics.lock:
                metrics.orders_delivered += 1
                metrics.rider_active_orders.get(rider_id, set()).discard(order_id)
        else:
            # Verify real server state in case the server committed DELIVERED right before a client timeout
            try:
                chk = await client.get(f"/api/orders/{order_id}", headers=headers)
                if chk.status_code == 200 and chk.json().get("status") == "DELIVERED":
                    async with metrics.lock:
                        metrics.orders_delivered += 1
                        metrics.rider_active_orders.get(rider_id, set()).discard(order_id)
            except Exception:
                pass
    except Exception as exc:
        await metrics.record_request(False, f"deliv_exc:{type(exc).__name__}:{exc}")
        try:
            chk = await client.get(f"/api/orders/{order_id}", headers=headers)
            if chk.status_code == 200 and chk.json().get("status") == "DELIVERED":
                async with metrics.lock:
                    metrics.orders_delivered += 1
                    metrics.rider_active_orders.get(rider_id, set()).discard(order_id)
        except Exception:
            pass


async def drive_order(
    client: httpx.AsyncClient,
    customer: dict[str, Any],
    restaurant: dict[str, Any],
    base_lat: float,
    base_lng: float,
    webhook_secret: str,
    sem: asyncio.Semaphore,
    metrics: SimMetrics,
) -> None:
    async with sem:
        idem_key = f"sim-{uuid.uuid4().hex}"
        cust_headers = {"Authorization": f"Bearer {customer['token']}", "Idempotency-Key": idem_key}
        rest_headers = {"Authorization": f"Bearer {restaurant['token']}"}
        price = round(random.choice([199.0, 299.0, 349.5, 499.0]), 2)
        payload = {
            "restaurant_id": restaurant["id"],
            "items": [{"name": "Combo Meal", "quantity": 1, "unit_price": price}],
            "delivery_lat": round(base_lat + random.uniform(-0.02, 0.02), 6),
            "delivery_lng": round(base_lng + random.uniform(-0.02, 0.02), 6),
        }
        try:
            create_resp = await client.post("/api/orders", json=payload, headers=cust_headers)
            ok = create_resp.status_code in (200, 201)
            await metrics.record_request(ok, f"create:{create_resp.status_code}")
            if not ok:
                return
            order = create_resp.json()
            order_id = order["id"]
            total = order["total"]
            async with metrics.lock:
                metrics.orders_created += 1

            # Signed payment webhook
            evt = {
                "id": f"evt_{uuid.uuid4().hex}",
                "type": "payment.succeeded",
                "data": {"order_id": order_id, "amount": total},
            }
            raw = json.dumps(evt, separators=(",", ":")).encode("utf-8")
            ts = int(time.time())
            wh_resp = await client.post(
                "/api/payments/webhook",
                content=raw,
                headers={"Content-Type": "application/json", "X-Signature": sign_webhook(webhook_secret, ts, raw)},
            )
            ok_pay = wh_resp.status_code == 200
            await metrics.record_request(ok_pay, f"pay:{wh_resp.status_code}")
            if not ok_pay:
                return
            async with metrics.lock:
                metrics.orders_paid += 1

            # Restaurant ACCEPTED
            acc_resp = await client.post(
                f"/api/orders/{order_id}/status",
                json={"status": "ACCEPTED"},
                headers=rest_headers,
            )
            ok_acc = acc_resp.status_code == 200
            await metrics.record_request(ok_acc, f"rest_accept:{acc_resp.status_code}")
            if not ok_acc:
                return
            async with metrics.lock:
                metrics.orders_accepted += 1

            # Restaurant READY (enqueues async dispatch)
            ready_ts = time.monotonic()
            rdy_resp = await client.post(
                f"/api/orders/{order_id}/status",
                json={"status": "READY"},
                headers=rest_headers,
            )
            ok_rdy = rdy_resp.status_code == 200
            await metrics.record_request(ok_rdy, f"rest_ready:{rdy_resp.status_code}")
            if ok_rdy:
                async with metrics.lock:
                    metrics.orders_ready += 1
                    metrics.order_ready_ts[order_id] = ready_ts
        except Exception as exc:
            await metrics.record_request(False, f"order_exc:{type(exc).__name__}:{exc}")


async def run_simulation(args: argparse.Namespace) -> dict[str, Any]:
    start_time = time.monotonic()
    base_lat, base_lng = 22.5726, 88.3639
    limits = httpx.Limits(max_connections=200, max_keepalive_connections=100)
    timeout = httpx.Timeout(30.0)
    metrics = SimMetrics()

    async with httpx.AsyncClient(base_url=args.base_url.rstrip("/"), limits=limits, timeout=timeout) as client:
        print(f"Bootstrapping {args.riders} riders, {args.restaurants} restaurants, {args.customers} customers ...")
        resp = await client.post(
            "/api/eval/actors",
            json={
                "riders": args.riders,
                "restaurants": args.restaurants,
                "customers": args.customers,
                "near": {"lat": base_lat, "lng": base_lng},
                "rider_capacity": args.rider_capacity,
            },
        )
        resp.raise_for_status()
        actors = resp.json()
        riders = actors["riders"]
        restaurants = actors["restaurants"]
        customers = actors["customers"]

        stop_event = asyncio.Event()
        rider_tasks = [
            asyncio.create_task(rider_loop(client, r, base_lat, base_lng, stop_event, metrics))
            for r in riders
        ]

        print(f"Dispatching {args.orders} orders with concurrency={args.concurrency} ...")
        sem = asyncio.Semaphore(args.concurrency)
        order_tasks = [
            asyncio.create_task(
                drive_order(
                    client,
                    customer=customers[i % len(customers)],
                    restaurant=restaurants[i % len(restaurants)],
                    base_lat=base_lat,
                    base_lng=base_lng,
                    webhook_secret=args.webhook_secret,
                    sem=sem,
                    metrics=metrics,
                )
            )
            for i in range(args.orders)
        ]
        await asyncio.gather(*order_tasks)

        # Wait until all created orders are delivered or duration expires
        deadline = start_time + args.duration
        while time.monotonic() < deadline:
            async with metrics.lock:
                if metrics.orders_delivered >= metrics.orders_ready and metrics.orders_ready > 0:
                    break
            await asyncio.sleep(1.0)

        stop_event.set()
        await asyncio.gather(*rider_tasks, return_exceptions=True)

    elapsed = round(time.monotonic() - start_time, 2)
    lats = metrics.dispatch_latencies_ms
    success_rate = (
        round(((metrics.total_requests - metrics.failed_requests) / metrics.total_requests) * 100.0, 2)
        if metrics.total_requests > 0
        else 0.0
    )

    report = {
        "base_url": args.base_url,
        "config": {
            "riders": args.riders,
            "orders": args.orders,
            "restaurants": args.restaurants,
            "customers": args.customers,
            "rider_capacity": args.rider_capacity,
            "duration_limit_sec": args.duration,
        },
        "summary": {
            "orders_created": metrics.orders_created,
            "orders_paid": metrics.orders_paid,
            "orders_dispatched": metrics.orders_dispatched,
            "orders_picked_up": metrics.orders_picked_up,
            "orders_delivered": metrics.orders_delivered,
            "offer_timeouts": metrics.offer_timeouts,
            "duplicate_assignments": metrics.duplicate_assignments,
            "capacity_violations": metrics.capacity_violations,
            "total_requests": metrics.total_requests,
            "failed_requests": metrics.failed_requests,
            "request_success_rate_pct": success_rate,
            "total_execution_time_sec": elapsed,
        },
        "dispatch_latency_ms": {
            "avg": round(statistics.mean(lats), 2) if lats else 0.0,
            "p50": percentile(lats, 50),
            "p95": percentile(lats, 95),
            "p99": percentile(lats, 99),
            "samples": len(lats),
        },
        "sample_errors": metrics.errors[:10],
    }
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Tomato Live async load simulator")
    parser.add_argument("--base-url", default="http://localhost:8000", help="Target API base URL")
    parser.add_argument("--riders", type=int, default=100)
    parser.add_argument("--orders", type=int, default=200)
    parser.add_argument("--restaurants", type=int, default=10)
    parser.add_argument("--customers", type=int, default=100)
    parser.add_argument("--rider-capacity", type=int, default=2)
    parser.add_argument("--duration", type=int, default=120)
    parser.add_argument("--concurrency", type=int, default=25)
    parser.add_argument(
        "--webhook-secret",
        default=os.getenv("PAYMENT_WEBHOOK_SECRET", "whsec_aiopen_r2_test"),
    )
    parser.add_argument("--output", default="", help="Optional JSON file path to save report")
    args = parser.parse_args()

    report = asyncio.run(run_simulation(args))
    formatted = json.dumps(report, indent=2)
    print(formatted)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(formatted)


if __name__ == "__main__":
    main()
