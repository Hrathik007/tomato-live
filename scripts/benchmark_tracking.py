"""Real SSE fan-out benchmark using Docker Compose API/PostgreSQL/Redis services."""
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
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import httpx

from app.config import settings

BASE_URL = os.getenv("TOMATO_BASE_URL", "http://localhost:8000")
DOCKER = os.getenv("DOCKER_BINARY", "docker")


def docker(*args):
    return subprocess.run([DOCKER, "compose", *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def percentiles(values):
    if not values:
        return {"p50": None, "p95": None, "p99": None}
    ordered = sorted(values)
    return {name: round(ordered[min(len(ordered) - 1, int((len(ordered) - 1) * p))], 3)
            for name, p in (("p50", .50), ("p95", .95), ("p99", .99))}


def pg_connections():
    sql = ("SELECT count(*),count(*) FILTER (WHERE state='active') "
           "FROM pg_stat_activity WHERE datname='tomato'")
    values = docker("exec", "-T", "postgres", "psql", "-U", "tomato", "-d", "tomato",
                    "-Atc", sql).split("|")
    return {"total": int(values[0]), "active": int(values[1])}


def api_memory():
    container = docker("ps", "-q", "api").splitlines()[0]
    return subprocess.run([DOCKER, "stats", "--no-stream", "--format", "{{.MemUsage}}",
        container], check=True, capture_output=True, text=True).stdout.strip()


async def provision(client):
    near = {"lat": random.uniform(-50, 50), "lng": random.uniform(-150, 150)}
    actors = await client.post("/api/eval/actors", json={"riders": 1, "restaurants": 1,
        "customers": 1, "near": near, "rider_capacity": 1})
    if actors.status_code != 200:
        raise RuntimeError(f"actor provisioning failed: {actors.status_code} {actors.text}")
    data = actors.json()
    rider, restaurant, customer = (data["riders"][0], data["restaurants"][0],
                                   data["customers"][0])
    delivery = {"lat": near["lat"] + .005, "lng": near["lng"] + .005}
    order = await client.post("/api/orders", headers={
        "Authorization": f"Bearer {customer['token']}", "Idempotency-Key": "sse-bench-" + str(uuid4())},
        json={"restaurant_id": restaurant["id"], "total": 199, "currency": "INR",
              "delivery": delivery})
    if order.status_code != 201:
        raise RuntimeError(f"order creation failed: {order.status_code} {order.text}")
    order_id = order.json()["id"]
    timestamp = int(time.time())
    raw = json.dumps({"id": "sse-bench-pay-" + str(uuid4()), "type": "payment.succeeded",
        "data": {"order_id": order_id, "amount": 199}}, separators=(",", ":")).encode()
    signature = hmac.new(settings.webhook_secret.encode(),
        str(timestamp).encode() + b"." + raw, hashlib.sha256).hexdigest()
    paid = await client.post("/api/payments/webhook", content=raw, headers={
        "Content-Type": "application/json", "X-Signature": f"t={timestamp},v1={signature}"})
    if paid.status_code != 200:
        raise RuntimeError(f"payment webhook failed: {paid.status_code} {paid.text}")
    headers = {"Authorization": f"Bearer {restaurant['token']}"}
    for status in ("ACCEPTED", "READY"):
        response = await client.post(f"/api/orders/{order_id}/status", headers=headers,
                                     json={"status": status})
        if response.status_code != 200:
            raise RuntimeError(f"status {status} failed: {response.status_code} {response.text}")
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        offers = await client.get(f"/api/riders/{rider['id']}/offers", headers={
            "Authorization": f"Bearer {rider['token']}"})
        item = next((offer for offer in offers.json().get("offers", [])
                     if offer["order_id"] == order_id), None)
        if item:
            accepted = await client.post(
                f"/api/riders/{rider['id']}/offers/{item['offer_id']}/accept",
                headers={"Authorization": f"Bearer {rider['token']}"})
            if accepted.status_code != 200:
                raise RuntimeError(f"offer acceptance failed: {accepted.status_code} {accepted.text}")
            return order_id, rider, customer, near
        await asyncio.sleep(.1)
    raise RuntimeError("timed out waiting for the benchmark rider offer")


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--connections", type=int, default=100)
    parser.add_argument("--duration-seconds", type=int, default=20)
    parser.add_argument("--gps-interval-seconds", type=float, default=5)
    parser.add_argument("--output", type=Path, default=Path("work/phase5-tracking-benchmark.json"))
    args = parser.parse_args()
    if args.connections < 1 or args.duration_seconds < 1 or args.gps_interval_seconds <= 0:
        parser.error("connections, duration, and GPS interval must be positive")

    limits = httpx.Limits(max_connections=args.connections + 16,
                          max_keepalive_connections=args.connections + 16)
    timeouts = httpx.Timeout(connect=10, read=None, write=30, pool=30)
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=timeouts, limits=limits) as client:
        order_id, rider, customer, near = await provision(client)
        channel = "tomato:track:" + order_id
        event_latency_ms = []
        event_counts = {"rider_location": 0, "eta_update": 0}
        successful_connections = 0
        failed_connections = 0
        unexpected_disconnects = 0
        ready = 0
        all_ready = asyncio.Event()
        stop = asyncio.Event()
        frame_errors = []

        async def consume():
            nonlocal successful_connections, failed_connections, unexpected_disconnects, ready
            try:
                async with client.stream("GET", f"/api/orders/{order_id}/track", headers={
                        "Authorization": f"Bearer {customer['token']}",
                        "Accept": "text/event-stream"}) as response:
                    if response.status_code != 200 or not response.headers.get(
                            "content-type", "").startswith("text/event-stream"):
                        failed_connections += 1
                        return
                    successful_connections += 1
                    frame_data = []
                    async for line in response.aiter_lines():
                        if line.startswith("data:"):
                            frame_data.append(line[5:].lstrip())
                        elif line == "" and frame_data:
                            try:
                                payload = json.loads("\n".join(frame_data))
                                frame_data.clear()
                                if payload.get("event_type") == "snapshot":
                                    ready += 1
                                    if ready >= args.connections:
                                        all_ready.set()
                                kind = payload.get("event_type")
                                if kind in event_counts:
                                    event_counts[kind] += 1
                                    stamp = datetime.fromisoformat(
                                        payload["server_timestamp"].replace("Z", "+00:00"))
                                    event_latency_ms.append(max(0, (datetime.now(timezone.utc) -
                                        stamp).total_seconds() * 1000))
                                if kind in {"tracking_unavailable", "resync"}:
                                    unexpected_disconnects += 1
                                    return
                            except Exception as exc:
                                frame_data.clear()
                                frame_errors.append(type(exc).__name__ + ": " + str(exc)[:150])
                        if stop.is_set():
                            return
                    if not stop.is_set():
                        unexpected_disconnects += 1
            except httpx.HTTPError as exc:
                failed_connections += 1
                frame_errors.append(type(exc).__name__ + ": " + str(exc)[:150])

        tasks = [asyncio.create_task(consume()) for _ in range(args.connections)]
        ready_deadline = time.monotonic() + 45
        while not all_ready.is_set() and time.monotonic() < ready_deadline:
            await asyncio.sleep(.05)
        if not all_ready.is_set():
            stop.set()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise RuntimeError(f"only {ready}/{args.connections} SSE snapshots established")

        before = {"api_memory": api_memory(), "postgres_connections": pg_connections(),
                  "redis_subscribers": int(docker("exec", "-T", "redis", "redis-cli",
                      "--raw", "PUBSUB", "NUMSUB", channel).splitlines()[-1])}
        ping_successes = 0
        ping_failures = 0
        start = time.monotonic()
        deadline = start + args.duration_seconds
        tick = 0
        while time.monotonic() < deadline:
            point = {"lat": near["lat"] + random.uniform(-.01, .01),
                     "lng": near["lng"] + random.uniform(-.01, .01)}
            response = await client.post(f"/api/riders/{rider['id']}/location",
                headers={"Authorization": f"Bearer {rider['token']}"}, json=point)
            if response.status_code == 200:
                ping_successes += 1
            else:
                ping_failures += 1
            tick += 1
            target = start + tick * args.gps_interval_seconds
            if target >= deadline:
                break
            await asyncio.sleep(max(0, target - time.monotonic()))
        await asyncio.sleep(2)
        expected_for_drain = successful_connections * ping_successes
        drain_deadline = time.monotonic() + 10
        while time.monotonic() < drain_deadline and any(
                event_counts[kind] < expected_for_drain for kind in event_counts):
            await asyncio.sleep(.1)
        during = {"api_memory": api_memory(), "postgres_connections": pg_connections(),
                  "redis_subscribers": int(docker("exec", "-T", "redis", "redis-cli",
                      "--raw", "PUBSUB", "NUMSUB", channel).splitlines()[-1])}
        stop.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        after = {"api_memory": api_memory(), "postgres_connections": pg_connections(),
                 "redis_subscribers": int(docker("exec", "-T", "redis", "redis-cli",
                     "--raw", "PUBSUB", "NUMSUB", channel).splitlines()[-1])}

    expected_per_type = successful_connections * ping_successes
    result = {
        "connections_requested": args.connections,
        "successful_sse_connections": successful_connections,
        "failed_sse_connections": failed_connections,
        "unexpected_disconnects": unexpected_disconnects,
        "duration_seconds": args.duration_seconds,
        "gps_interval_seconds": args.gps_interval_seconds,
        "successful_location_pings": ping_successes,
        "failed_location_pings": ping_failures,
        "observed_gps_ping_cadence_seconds": args.gps_interval_seconds,
        "expected_events_per_type": expected_per_type,
        "events_received": event_counts,
        "event_delivery_completeness_per_type": {
            kind: (count / expected_per_type if expected_per_type else None)
            for kind, count in event_counts.items()},
        "location_event_delivery_latency_ms": percentiles(event_latency_ms),
        "api_process_memory_and_connections": {"before": before, "during": during,
                                                "after_disconnect": after},
        "redis_subscriber_count": {"expected": successful_connections,
                                   "before_disconnect": during["redis_subscribers"],
                                   "after_disconnect": after["redis_subscribers"]},
        "stream_errors": frame_errors,
        "redis_pubsub_durable_replay": False,
        "environment": "local Docker Compose; one API and two dispatch workers; not a production capacity claim",
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
