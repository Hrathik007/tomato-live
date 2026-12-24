"""Configurable real HTTP order and moving-rider simulator.

Default workload: 100 riders, capacity 2, 200 orders over 60 seconds,
five-second GPS updates, signed payment webhooks, and concurrent acceptance and
delivery. Requires the Docker Compose stack with ENABLE_EVAL_HOOKS=true.
"""
import argparse
import asyncio
import hashlib
import hmac
import json
import os
import random
import statistics
import subprocess
import time
from collections import Counter
from pathlib import Path
from uuid import uuid4

import httpx

from app.config import settings

BASE_URL = os.getenv("TOMATO_BASE_URL", "http://localhost:8000")
DOCKER = os.getenv("DOCKER_BINARY", "docker")
CENTER = {"lat": 40.7128, "lng": -74.0060}


def docker(*args):
    return subprocess.run([DOCKER, "compose", *args], check=True, capture_output=True,
                          text=True).stdout.strip()


def percentiles(values):
    if not values:
        return {"p50": None, "p95": None, "p99": None}
    values = sorted(values)
    def at(p):
        return round(values[min(len(values) - 1, int((len(values) - 1) * p))], 3)
    return {"p50": at(.50), "p95": at(.95), "p99": at(.99)}


class Runner:
    def __init__(self, client, max_concurrency):
        self.client = client
        self.sem = asyncio.Semaphore(max_concurrency)
        self.statuses = Counter()
        self.exceptions = 0
        self.exception_details = []
        self.connect_retries = 0
        self.connect_error_causes = Counter()
        self.samples = []
        self.location_samples = []
        self.orders = []
        self.ready_at = {}
        self.first_offer_at = {}
        self.assigned_at = {}
        self.seen_offers = set()
        self.capacity_violation_samples = 0
        self.max_capacity_violation_riders = 0
        self.stop_at = None
        self.dispatch_recovery = "Validated separately by the Phase 8 Celery restart and duplicate-task check."

    async def request(self, method, path, **kwargs):
        started = time.perf_counter()
        try:
            async with self.sem:
                for attempt in range(3):
                    try:
                        response = await self.client.request(method, path, **kwargs)
                        break
                    except httpx.ConnectError as exc:
                        # A connection failure occurs before the HTTP request is sent.
                        # Preserve TLS verification and surface certificate failures.
                        cause = exc
                        chain = []
                        messages = []
                        while cause is not None:
                            chain.append(type(cause).__name__)
                            messages.append(str(cause).lower())
                            cause = cause.__cause__
                        self.connect_error_causes["/".join(chain)] += 1
                        certificate_error = any("certificate" in m for m in messages)
                        if attempt == 2 or certificate_error:
                            raise
                        self.connect_retries += 1
                        await asyncio.sleep((0.15 * 2 ** attempt) + random.uniform(0, 0.1))
            self.samples.append((time.perf_counter() - started) * 1000)
            if method == "POST" and path.endswith("/location"):
                self.location_samples.append((time.perf_counter() - started) * 1000)
            self.statuses[response.status_code] += 1
            return response
        except Exception as exc:
            self.samples.append((time.perf_counter() - started) * 1000)
            self.exceptions += 1
            self.exception_details.append({"method": method, "path": path,
                                           "exception": type(exc).__name__})
            return None


async def make_actors(runner):
    actors = []
    while len(actors) < runner.rider_count:
        batch = min(500, runner.rider_count - len(actors))
        response = await runner.request("POST", "/api/eval/actors", json={
            "riders": batch, "restaurants": 0, "customers": 0,
            "near": CENTER, "rider_capacity": runner.capacity})
        if not response or response.status_code != 200:
            raise RuntimeError("could not create evaluation riders")
        actors.extend(response.json()["riders"])
    restaurants, customers = [], []
    for role, count, target in (("restaurants", runner.restaurant_count, restaurants),
                                ("customers", runner.customer_count, customers)):
        while len(target) < count:
            body = {"riders": 0, "restaurants": 0, "customers": 0,
                    "near": CENTER, "rider_capacity": runner.capacity}
            body[role] = min(500, count - len(target))
            response = await runner.request("POST", "/api/eval/actors", json=body)
            if response is None or response.status_code != 200:
                raise RuntimeError("could not create evaluation actors")
            target.extend(response.json()[role])
    return actors, restaurants, customers


async def create_order(runner, customer, restaurant, index, launched_at):
    key = f"sim-{uuid4()}"
    delivery = {"lat": CENTER["lat"] + random.uniform(-.006, .006),
                "lng": CENTER["lng"] + random.uniform(-.006, .006)}
    response = await runner.request("POST", "/api/orders",
        headers={"Authorization": f"Bearer {customer['token']}", "Idempotency-Key": key},
        json={"restaurant_id": restaurant["id"], "total": 250, "currency": "INR",
              "delivery": delivery})
    if not response or response.status_code != 201:
        return None
    order_id = response.json()["id"]
    runner.orders.append(order_id)
    timestamp = int(time.time())
    raw = json.dumps({"id": f"evt-{uuid4()}", "type": "payment.succeeded",
        "data": {"order_id": order_id, "amount": 250}}, separators=(",", ":")).encode()
    digest = hmac.new(settings.webhook_secret.encode(), str(timestamp).encode() + b"." + raw,
                      hashlib.sha256).hexdigest()
    payment = await runner.request("POST", "/api/payments/webhook", content=raw, headers={
        "Content-Type": "application/json", "X-Signature": f"t={timestamp},v1={digest}"})
    if not payment or payment.status_code != 200:
        return order_id
    restaurant_headers = {"Authorization": f"Bearer {restaurant['token']}"}
    for status in ("ACCEPTED", "READY"):
        if status == "READY":
            runner.ready_at[order_id] = time.monotonic()
        changed = await runner.request("POST", f"/api/orders/{order_id}/status",
            headers=restaurant_headers, json={"status": status})
        if not changed or changed.status_code != 200:
            return order_id
    return order_id


async def rider_gps_loop(runner, riders):
    started = time.monotonic()
    tick = 0
    phases = [random.random() * 6.283185 for _ in riders]
    import math
    while time.monotonic() < runner.stop_at:
        tick += 1
        async def ping(rider, index):
            angle = phases[index] + tick * .08
            radius = .001 + (index % 20) * .00015
            point = {"lat": CENTER["lat"] + radius * math.sin(angle),
                     "lng": CENTER["lng"] + radius * math.cos(angle),
                     "heading": (angle * 180 / math.pi) % 360}
            response = await runner.request("POST", f"/api/riders/{rider['id']}/location",
                headers={"Authorization": f"Bearer {rider['token']}"}, json=point)
            if response is not None and response.status_code == 200:
                runner.location_successes += 1
        await asyncio.gather(*(ping(rider, index) for index, rider in enumerate(riders)))
        target = started + tick * 5
        await asyncio.sleep(max(0, min(target, runner.stop_at) - time.monotonic()))


async def rider_offer_loop(runner, riders):
    async def poll(rider):
        response = await runner.request("GET", f"/api/riders/{rider['id']}/offers",
            headers={"Authorization": f"Bearer {rider['token']}"})
        if not response or response.status_code != 200:
            return
        for item in response.json().get("offers", []):
            offer_id = item["offer_id"]
            if offer_id in runner.seen_offers:
                continue
            runner.seen_offers.add(offer_id)
            runner.first_offer_at.setdefault(item["order_id"], time.monotonic())
            accepted = await runner.request("POST",
                f"/api/riders/{rider['id']}/offers/{offer_id}/accept",
                headers={"Authorization": f"Bearer {rider['token']}"})
            if not accepted or accepted.status_code != 200:
                if accepted is None or accepted.status_code >= 500:
                    runner.seen_offers.discard(offer_id)
                continue
            order_id = item["order_id"]
            runner.assigned_at[order_id] = time.monotonic()
            for status in ("PICKED_UP", "DELIVERED"):
                await runner.request("POST", f"/api/orders/{order_id}/status",
                    headers={"Authorization": f"Bearer {rider['token']}"},
                    json={"status": status})
    while time.monotonic() < runner.stop_at:
        await asyncio.gather(*(poll(rider) for rider in riders))
        await asyncio.sleep(runner.poll_seconds)


async def monitor_capacity(runner):
    statement = ("SELECT count(*) FROM (SELECT a.id FROM actors a JOIN order_assignments x "
        "ON x.rider_id=a.id AND x.released_at IS NULL WHERE a.role='rider' "
        "GROUP BY a.id,a.capacity HAVING count(*)>a.capacity) v")
    while time.monotonic() < runner.stop_at:
        try:
            count = int(await asyncio.to_thread(docker, "exec", "-T", "postgres", "psql", "-U",
                "tomato", "-d", "tomato", "-Atc", statement))
            if count:
                runner.capacity_violation_samples += 1
                runner.max_capacity_violation_riders = max(runner.max_capacity_violation_riders, count)
        except Exception:
            runner.exceptions += 1
        await asyncio.sleep(1)


def database_metrics(order_ids):
    if not order_ids:
        return {"orders_created": 0}
    ids = ",".join(f"'{item}'" for item in order_ids)
    script = f"""
import json
from sqlalchemy import text
from app.db import engine
ids = [{','.join(repr(i) for i in order_ids)}]
with engine.connect() as c:
    total = len(ids)
    ready = c.execute(text(\"SELECT count(*) FROM orders WHERE id=ANY(:ids) AND status IN ('READY','PICKED_UP','DELIVERED')\"), {{'ids': ids}}).scalar_one()
    assigned = c.execute(text(\"SELECT count(*) FROM orders WHERE id=ANY(:ids) AND rider_id IS NOT NULL\"), {{'ids': ids}}).scalar_one()
    delivered = c.execute(text(\"SELECT count(*) FROM orders WHERE id=ANY(:ids) AND status='DELIVERED'\"), {{'ids': ids}}).scalar_one()
    unassigned = c.execute(text(\"SELECT count(*) FROM orders WHERE id=ANY(:ids) AND status='READY' AND rider_id IS NULL\"), {{'ids': ids}}).scalar_one()
    expired = c.execute(text(\"SELECT count(*) FROM offers WHERE order_id=ANY(:ids) AND state='EXPIRED'\"), {{'ids': ids}}).scalar_one()
    duplicates = c.execute(text(\"SELECT count(*) FROM (SELECT order_id FROM order_events WHERE order_id=ANY(:ids) AND kind='dispatch.assigned' GROUP BY order_id HAVING count(*)>1) d\"), {{'ids': ids}}).scalar_one()
    expired_accepts = c.execute(text(\"SELECT count(*) FROM offers WHERE order_id=ANY(:ids) AND state='ACCEPTED' AND responded_at>=expires_at\"), {{'ids': ids}}).scalar_one()
    unauthorized = c.execute(text(\"SELECT count(*) FROM orders o LEFT JOIN actors a ON a.id=o.rider_id WHERE o.id=ANY(:ids) AND o.rider_id IS NOT NULL AND (a.role IS DISTINCT FROM 'rider' OR NOT EXISTS (SELECT 1 FROM offers f WHERE f.order_id=o.id AND f.rider_id=o.rider_id AND f.state='ACCEPTED') OR NOT EXISTS (SELECT 1 FROM order_events e WHERE e.order_id=o.id AND e.kind='dispatch.assigned' AND e.actor_id=o.rider_id))\"), {{'ids': ids}}).scalar_one()
    cap = c.execute(text(\"SELECT count(*) FROM (SELECT a.id FROM actors a JOIN order_assignments x ON x.rider_id=a.id AND x.released_at IS NULL WHERE a.role='rider' GROUP BY a.id,a.capacity HAVING count(*)>a.capacity) v\")).scalar_one()
    lat = c.execute(text(\"WITH ready AS (SELECT DISTINCT ON(order_id) order_id,created_at FROM order_events WHERE order_id=ANY(:ids) AND kind='order.status' AND payload->>'status'='READY' ORDER BY order_id,created_at), offers AS (SELECT order_id,min(created_at) at FROM offers WHERE order_id=ANY(:ids) GROUP BY order_id), assigned AS (SELECT order_id,min(created_at) at FROM order_events WHERE order_id=ANY(:ids) AND kind='dispatch.assigned' GROUP BY order_id) SELECT percentile_cont(.5) WITHIN GROUP (ORDER BY extract(epoch from (offers.at-ready.created_at))*1000), percentile_cont(.95) WITHIN GROUP (ORDER BY extract(epoch from (offers.at-ready.created_at))*1000), percentile_cont(.99) WITHIN GROUP (ORDER BY extract(epoch from (offers.at-ready.created_at))*1000), percentile_cont(.5) WITHIN GROUP (ORDER BY extract(epoch from (assigned.at-ready.created_at))*1000), percentile_cont(.95) WITHIN GROUP (ORDER BY extract(epoch from (assigned.at-ready.created_at))*1000), percentile_cont(.99) WITHIN GROUP (ORDER BY extract(epoch from (assigned.at-ready.created_at))*1000) FROM ready LEFT JOIN offers USING(order_id) LEFT JOIN assigned USING(order_id)\"), {{'ids': ids}}).one()
print(json.dumps({{'orders_created': total, 'orders_ready': ready, 'orders_assigned': assigned, 'orders_delivered': delivered, 'orders_unassigned_ready': unassigned, 'expired_offers': expired, 'duplicate_assignment_count': duplicates, 'successful_expired_acceptances': expired_accepts, 'unauthorized_assignment_count': unauthorized, 'capacity_violation_count_after_run': cap, 'ready_to_first_offer_latency_ms': {{'p50': lat[0], 'p95': lat[1], 'p99': lat[2]}}, 'ready_to_accepted_assignment_latency_ms': {{'p50': lat[3], 'p95': lat[4], 'p99': lat[5]}}}}))
"""
    result = subprocess.run([DOCKER, "compose", "exec", "-T", "api", "python", "-c", script],
                            check=True, capture_output=True, text=True)
    return json.loads(result.stdout)


async def main(defaults=None):
    global CENTER
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default=BASE_URL, help="Target API URL")
    parser.add_argument("--http-only", action="store_true",
                        help="Avoid local Docker diagnostics for a remote API")
    parser.add_argument("--orders", type=int, default=200)
    parser.add_argument("--riders", type=int, default=100)
    parser.add_argument("--restaurants", type=int, default=2)
    parser.add_argument("--customers", type=int, default=200)
    parser.add_argument("--capacity", type=int, default=2)
    parser.add_argument("--poll-seconds", type=float, default=2)
    parser.add_argument("--center-lat", type=float, default=CENTER["lat"])
    parser.add_argument("--center-lng", type=float, default=CENTER["lng"])
    parser.add_argument("--duration-seconds", type=int, default=60)
    parser.add_argument("--drain-seconds", type=int, default=60)
    parser.add_argument("--concurrency", type=int, default=200)
    parser.add_argument("--output", type=Path, default=Path("work/simulator-report.json"))
    if defaults:
        parser.set_defaults(**defaults)
    args = parser.parse_args()
    if min(args.orders, args.riders, args.restaurants, args.customers, args.capacity,
           args.duration_seconds, args.concurrency) < 1 or args.capacity > 20 or args.poll_seconds <= 0 or args.drain_seconds < 0:
        parser.error("counts and durations must be positive; capacity must be at most 20")
    if not (-89 <= args.center_lat <= 89 and -179 <= args.center_lng <= 179):
        parser.error("center must be within latitude +/-89 and longitude +/-179")
    CENTER = {"lat": args.center_lat, "lng": args.center_lng}
    limits = httpx.Limits(max_connections=args.concurrency, max_keepalive_connections=args.concurrency, keepalive_expiry=2)
    async with httpx.AsyncClient(base_url=args.base_url, timeout=30, limits=limits) as client:
        runner = Runner(client, args.concurrency)
        runner.rider_count, runner.restaurant_count = args.riders, args.restaurants
        runner.customer_count, runner.capacity = args.customers, args.capacity
        runner.poll_seconds, runner.location_successes = args.poll_seconds, 0
        riders, restaurants, customers = await make_actors(runner)
        started = time.monotonic()
        runner.stop_at = started + args.duration_seconds + args.drain_seconds
        loops = [asyncio.create_task(rider_gps_loop(runner, riders)),
                 asyncio.create_task(rider_offer_loop(runner, riders))]
        if not args.http_only:
            loops.append(asyncio.create_task(monitor_capacity(runner)))

        async def generate_orders():
            tasks = []
            for i in range(args.orders):
                customer, restaurant = customers[i % len(customers)], restaurants[i % len(restaurants)]
                target = started + i * args.duration_seconds / args.orders
                delay = target - time.monotonic()
                if delay > 0:
                    await asyncio.sleep(delay)
                tasks.append(asyncio.create_task(
                    create_order(runner, customer, restaurant, i, target)))
                if i and i % 50 == 0:
                    print(f"scheduled {i} orders", flush=True)
            await asyncio.gather(*tasks)

        await generate_orders()
        generation_finished = time.monotonic()
        if time.monotonic() < runner.stop_at:
            await asyncio.sleep(runner.stop_at - time.monotonic())
        await asyncio.gather(*loops)
    db_metrics = ({"orders_created": len(runner.orders), "orders_assigned": len(runner.assigned_at),
                   "database_invariants": "unavailable in HTTP-only mode"} if args.http_only
                  else await asyncio.to_thread(database_metrics, runner.orders))
    try:
        if args.http_only:
            raise RuntimeError("Local queue diagnostics disabled")
        pending = {
            "queued_tasks": json.loads(docker("exec", "-T", "redis", "redis-cli",
                                               "--json", "LLEN", "tomato-dispatch")),
            "unacknowledged_tasks": json.loads(docker("exec", "-T", "redis", "redis-cli",
                                                       "--json", "HLEN", "unacked")),
        }
    except Exception:
        pending = "unavailable"
    result = {**db_metrics, "configured_orders": args.orders,
        "generation_window_seconds": args.duration_seconds, "center": CENTER,
        "actual_generation_seconds": round(generation_finished - started, 2),
        "rider_gps_cadence_seconds": 5, "rider_count": len(riders), "restaurant_count": len(restaurants),
        "customer_count": len(customers), "rider_capacity": args.capacity,
        "location_successes": runner.location_successes,
        "location_ingestion_per_second": round(runner.location_successes / max(1, args.duration_seconds + args.drain_seconds), 2),
        "http_request_latency_ms": percentiles(runner.samples),
        "location_ingestion_latency_ms": percentiles(runner.location_samples),
        "ready_to_first_offer_http_observation_ms": percentiles([
            (runner.first_offer_at[order_id] - ready_at) * 1000
            for order_id, ready_at in runner.ready_at.items()
            if order_id in runner.first_offer_at]),
        "ready_to_assignment_http_observation_ms": percentiles([
            (runner.assigned_at[order_id] - runner.ready_at[order_id]) * 1000
            for order_id in runner.ready_at if order_id in runner.assigned_at]),
        "capacity_violation_samples_during_run": None if args.http_only else runner.capacity_violation_samples,
        "max_capacity_violation_riders_during_run": None if args.http_only else runner.max_capacity_violation_riders,
        "http_status_counts": dict(runner.statuses), "http_exceptions": runner.exceptions,
        "connection_retries": runner.connect_retries,
        "connection_error_causes": dict(runner.connect_error_causes),
        "api_failures": runner.exceptions + sum(value for code, value in runner.statuses.items() if code >= 400),
        "http_exception_details": runner.exception_details,
        "http_failures_5xx": sum(value for code, value in runner.statuses.items() if code >= 500),
        "queue_pending_summary": pending, "worker_recovery": runner.dispatch_recovery,
        "environment": ("HTTP-only target; database invariants unverified" if args.http_only
                        else "local Docker Compose; not a production capacity claim")}
    result["unassigned_order_explanation"] = (
        "Orders not assigned by the drain deadline had no nearby online rider with capacity, "
        "or were still waiting for the bounded retry window; inspect their dispatch_retry_at and offers rows.")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2, default=str) + "\n")
    print(json.dumps(result, indent=2, default=str))


if __name__ == "__main__":
    asyncio.run(main())
