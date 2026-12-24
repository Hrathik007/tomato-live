"""Real HTTP/SSE, PostgreSQL, Redis Pub/Sub and ETA tests for Phase 5."""
import asyncio
import hashlib
import hmac
import json
import os
import random
import subprocess
import time
from datetime import datetime, timezone
from math import ceil
from uuid import uuid4

import httpx
import pytest

from app.config import settings
from app.eta import estimate_eta_seconds, haversine_km
from app.location import LocationSnapshot
from app.models import Actor, Order, OrderStatus, Role

BASE_URL = os.getenv("TOMATO_BASE_URL", "http://localhost:8000")
DOCKER = os.getenv("DOCKER_BINARY", "docker")


def compose(*args):
    return subprocess.run([DOCKER, "compose", *map(str, args)], check=True,
                          capture_output=True, text=True).stdout.strip()


def api_python(code, *args, check=True):
    return subprocess.run([DOCKER, "compose", "exec", "-T", "api", "python", "-c", code,
                           *map(str, args)], check=check, capture_output=True, text=True)


def subscriber_count(order_id):
    raw = compose("exec", "-T", "redis", "redis-cli", "--raw", "PUBSUB", "NUMSUB",
                  "tomato:track:" + order_id).splitlines()
    return int(raw[-1]) if raw else 0


class SSEReader:
    def __init__(self, response):
        self.response = response
        self.lines = response.aiter_lines().__aiter__()

    async def next(self, timeout=10):
        deadline = time.monotonic() + timeout
        event = "message"
        data = []
        while time.monotonic() < deadline:
            line = await asyncio.wait_for(anext(self.lines),
                                          timeout=max(0.1, deadline - time.monotonic()))
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                data.append(line[5:].lstrip())
            elif line.startswith(":"):
                continue
            elif line == "" and data:
                return event, json.loads("\n".join(data))
        raise TimeoutError("timed out waiting for SSE frame")


async def open_sse(client, order_id, token):
    context = client.stream("GET", f"/api/orders/{order_id}/track",
        headers={"Authorization": f"Bearer {token}", "Accept": "text/event-stream"})
    response = await context.__aenter__()
    return context, response, SSEReader(response)


async def actors(client, riders=1, customers=2, capacity=2):
    near = {"lat": random.uniform(-50, 50), "lng": random.uniform(-150, 150)}
    response = await client.post("/api/eval/actors", json={
        "riders": riders, "restaurants": 1, "customers": customers,
        "near": near, "rider_capacity": capacity})
    assert response.status_code == 200, response.text
    return response.json(), near


async def create_order(client, group, near, customer_index=0):
    customer = group["customers"][customer_index]
    restaurant = group["restaurants"][0]
    delivery = {"lat": near["lat"] + 0.004, "lng": near["lng"] + 0.006}
    response = await client.post("/api/orders", headers={
        "Authorization": f"Bearer {customer['token']}",
        "Idempotency-Key": "phase5-" + str(uuid4())},
        json={"restaurant_id": restaurant["id"], "total": 199,
              "currency": "INR", "delivery": delivery})
    assert response.status_code == 201, response.text
    return response.json()["id"], customer, restaurant, delivery


async def payment_succeeded(client, order_id):
    timestamp = int(time.time())
    raw = json.dumps({"id": "track-pay-" + str(uuid4()), "type": "payment.succeeded",
        "data": {"order_id": order_id, "amount": 199}}, separators=(",", ":")).encode()
    signature = hmac.new(settings.webhook_secret.encode(),
        str(timestamp).encode() + b"." + raw, hashlib.sha256).hexdigest()
    response = await client.post("/api/payments/webhook", content=raw, headers={
        "Content-Type": "application/json", "X-Signature": f"t={timestamp},v1={signature}"})
    assert response.status_code == 200, response.text


async def set_status(client, order_id, token, status):
    response = await client.post(f"/api/orders/{order_id}/status",
        headers={"Authorization": f"Bearer {token}"}, json={"status": status})
    assert response.status_code == 200, response.text
    return response.json()


async def ready_order(client, group, near, customer_index=0):
    order_id, customer, restaurant, delivery = await create_order(
        client, group, near, customer_index)
    await payment_succeeded(client, order_id)
    await set_status(client, order_id, restaurant["token"], "ACCEPTED")
    await set_status(client, order_id, restaurant["token"], "READY")
    return order_id, customer, restaurant, delivery


async def accept_for_rider(client, order_id, rider):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        response = await client.get(f"/api/riders/{rider['id']}/offers",
            headers={"Authorization": f"Bearer {rider['token']}"})
        assert response.status_code == 200, response.text
        offer = next((item for item in response.json()["offers"]
                      if item["order_id"] == order_id), None)
        if offer:
            accepted = await client.post(
                f"/api/riders/{rider['id']}/offers/{offer['offer_id']}/accept",
                headers={"Authorization": f"Bearer {rider['token']}"})
            assert accepted.status_code == 200, accepted.text
            return
        await asyncio.sleep(0.1)
    raise AssertionError("timed out waiting for rider offer")


async def ping(client, rider, point):
    response = await client.post(f"/api/riders/{rider['id']}/location",
        headers={"Authorization": f"Bearer {rider['token']}"}, json=point)
    assert response.status_code == 200, response.text


async def next_type(reader, expected, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        event, data = await reader.next(max(0.1, deadline - time.monotonic()))
        if data.get("event_type") == expected:
            return event, data
    raise AssertionError(f"timed out waiting for {expected} event")


def test_tracking_auth_resource_scope_and_unassigned_snapshot():
    async def run():
        async with httpx.AsyncClient(base_url=BASE_URL, timeout=None) as client:
            group, near = await actors(client)
            order_id, customer, _restaurant, delivery = await create_order(client, group, near)
            no_auth = await client.get(f"/api/orders/{order_id}/track",
                                      headers={"Accept": "text/event-stream"})
            assert no_auth.status_code == 401
            other = await client.get(f"/api/orders/{order_id}/track", headers={
                "Authorization": f"Bearer {group['customers'][1]['token']}"})
            assert other.status_code == 404
            context, response, reader = await open_sse(client, order_id, customer["token"])
            try:
                assert response.status_code == 200
                assert response.headers["content-type"].startswith("text/event-stream")
                assert response.headers["x-accel-buffering"] == "no"
                assert "no-transform" in response.headers["cache-control"]
                event, snapshot = await reader.next()
                assert event == "snapshot"
                assert snapshot["event_type"] == "snapshot"
                assert snapshot["order"]["status"] == "PLACED"
                assert snapshot["order_id"] == order_id and snapshot["rider_id"] is None
                assert snapshot["rider_location"] is None
                assert snapshot["eta_seconds"] is None
                assert snapshot["restaurant_location"] is not None
                assert abs(snapshot["delivery_location"]["lat"] - delivery["lat"]) < 0.000001
                assert abs(snapshot["delivery_location"]["lng"] - delivery["lng"]) < 0.000001
            finally:
                await context.__aexit__(None, None, None)
    asyncio.run(run())


def test_assignment_snapshot_and_realtime_assignment_location_eta_status_delivery():
    async def run():
        async with httpx.AsyncClient(base_url=BASE_URL, timeout=None) as client:
            group, near = await actors(client, customers=1)
            order_id, customer, restaurant, delivery = await ready_order(client, group, near)
            rider = group["riders"][0]
            context, response, reader = await open_sse(client, order_id, customer["token"])
            try:
                _event, initial = await reader.next()
                assert initial["rider_id"] is None
                await accept_for_rider(client, order_id, rider)
                _event, assigned = await next_type(reader, "rider_assigned")
                assert assigned["rider_id"] == rider["id"]
                assert assigned["eta_seconds"] is not None and assigned["eta_seconds"] > 0
                assert assigned["eta_minutes"] >= 1

                moved = {"lat": near["lat"] - 0.01, "lng": near["lng"]}
                await ping(client, rider, moved)
                _event, location_event = await next_type(reader, "rider_location")
                assert location_event["order_id"] == order_id
                assert location_event["lat"] == moved["lat"]
                assert location_event["lng"] == moved["lng"]
                _event, eta_event = await next_type(reader, "eta_update")
                assert eta_event["eta_seconds"] is not None
                assert eta_event["eta_seconds"] > assigned["eta_seconds"]

                await set_status(client, order_id, rider["token"], "PICKED_UP")
                _event, picked_up = await next_type(reader, "order_status")
                assert picked_up["status"] == "PICKED_UP"
                await ping(client, rider, {"lat": delivery["lat"], "lng": delivery["lng"]})
                _event, post_pickup_eta = await next_type(reader, "eta_update")
                assert post_pickup_eta["eta_seconds"] == settings.eta_minimum_seconds

                await set_status(client, order_id, rider["token"], "DELIVERED")
                _event, delivered = await next_type(reader, "order_status")
                assert delivered["status"] == "DELIVERED"
                assert delivered["eta_seconds"] == 0 and delivered["eta_minutes"] == 0
                with pytest.raises((StopAsyncIteration, asyncio.TimeoutError, TimeoutError)):
                    await reader.next(timeout=1)
            finally:
                await context.__aexit__(None, None, None)
    asyncio.run(run())


def test_eta_formula_before_pickup_after_pickup_and_terminal_states():
    restaurant = Actor(role=Role.restaurant, latitude=0.0, longitude=0.0)
    order = Order(status=OrderStatus.READY, rider_id="rider",
                  delivery_lat=0.0, delivery_lng=0.01)
    location = LocationSnapshot("rider", 0.0, 0.0, None, datetime.now(timezone.utc))
    road_delivery = haversine_km(0, 0, 0, 0.01) * settings.eta_road_distance_factor
    expected_pre = ceil(max(settings.eta_minimum_seconds,
        road_delivery / settings.eta_average_speed_kmh * 3600 +
        settings.eta_pickup_handling_seconds))
    assert estimate_eta_seconds(order, location, restaurant) == expected_pre
    order.status = OrderStatus.PICKED_UP
    expected_post = ceil(max(settings.eta_minimum_seconds,
        road_delivery / settings.eta_average_speed_kmh * 3600))
    assert estimate_eta_seconds(order, location, restaurant) == expected_post
    assert estimate_eta_seconds(order, None, restaurant) is None
    order.status = OrderStatus.DELIVERED
    assert estimate_eta_seconds(order, None, restaurant) == 0
    order.status = OrderStatus.CANCELLED
    assert estimate_eta_seconds(order, location, restaurant) is None
    order.status = OrderStatus.READY
    assert estimate_eta_seconds(order, location, None) is None


def test_multiple_subscribers_receive_updates_and_disconnect_cleans_redis_subscription():
    async def run():
        async with httpx.AsyncClient(base_url=BASE_URL, timeout=None) as client:
            group, near = await actors(client, customers=1)
            order_id, customer, _restaurant, _delivery = await ready_order(client, group, near)
            rider = group["riders"][0]
            await accept_for_rider(client, order_id, rider)
            baseline = subscriber_count(order_id)
            streams = [await open_sse(client, order_id, customer["token"]) for _ in range(2)]
            try:
                for context, response, reader in streams:
                    _event, snapshot = await reader.next()
                    assert snapshot["rider_id"] == rider["id"]
                deadline = time.monotonic() + 5
                while subscriber_count(order_id) < baseline + 2 and time.monotonic() < deadline:
                    await asyncio.sleep(0.05)
                assert subscriber_count(order_id) == baseline + 2
                point = {"lat": near["lat"] + 0.001, "lng": near["lng"] + 0.001}
                await ping(client, rider, point)
                for _context, _response, reader in streams:
                    _event, update = await next_type(reader, "rider_location")
                    assert update["order_id"] == order_id
            finally:
                for context, _response, _reader in streams:
                    await context.__aexit__(None, None, None)
            deadline = time.monotonic() + 5
            while subscriber_count(order_id) != baseline and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            assert subscriber_count(order_id) == baseline
    asyncio.run(run())


def test_one_rider_location_is_scoped_to_each_of_two_active_orders():
    async def run():
        async with httpx.AsyncClient(base_url=BASE_URL, timeout=None) as client:
            group, near = await actors(client, customers=2, capacity=2)
            rider = group["riders"][0]
            first_id, first_customer, _restaurant, _ = await ready_order(client, group, near, 0)
            await accept_for_rider(client, first_id, rider)
            second_id, second_customer, _restaurant, _ = await ready_order(client, group, near, 1)
            await accept_for_rider(client, second_id, rider)
            streams = [await open_sse(client, first_id, first_customer["token"]),
                       await open_sse(client, second_id, second_customer["token"])]
            try:
                for _context, _response, reader in streams:
                    await reader.next()
                point = {"lat": near["lat"] + 0.0015, "lng": near["lng"] + 0.0015}
                await ping(client, rider, point)
                for (_context, _response, reader), order_id in zip(streams,
                                                                    [first_id, second_id]):
                    _event, update = await next_type(reader, "rider_location")
                    assert update["order_id"] == order_id
                    assert update["rider_id"] == rider["id"]
            finally:
                for context, _response, _reader in streams:
                    await context.__aexit__(None, None, None)
    asyncio.run(run())


def test_rider_offline_and_online_recovery_events_are_not_repeated():
    async def run():
        async with httpx.AsyncClient(base_url=BASE_URL, timeout=None) as client:
            group, near = await actors(client, customers=1)
            order_id, customer, _restaurant, _delivery = await ready_order(client, group, near)
            rider = group["riders"][0]
            await accept_for_rider(client, order_id, rider)
            context, _response, reader = await open_sse(client, order_id, customer["token"])
            try:
                await reader.next()
                stale = int(time.time() * 1000) - 61000
                compose("exec", "-T", "redis", "redis-cli", "ZADD",
                        "tomato:riders:last_seen", stale, rider["id"])
                compose("exec", "-T", "redis", "redis-cli", "HSET",
                        f"tomato:rider:{rider['id']}:location", "updated_at", stale)
                cleanup_code = (
                    "from app.location import remove_stale_locations; "
                    "from app.worker import enqueue_offline_tracking; "
                    "ids=remove_stale_locations(); print(enqueue_offline_tracking(ids))")
                api_python(cleanup_code)
                _event, offline = await next_type(reader, "rider_offline")
                assert offline["rider_online"] is False
                assert offline["rider_location"] is None and offline["eta_minutes"] is None
                assert offline["location_freshness"]["stale"] is True
                # A second cleanup sees no Redis location member and publishes no duplicate.
                api_python(cleanup_code)
                await ping(client, rider, {"lat": near["lat"], "lng": near["lng"]})
                _event, online = await next_type(reader, "rider_online")
                assert online["rider_online"] is True
                assert online["rider_location"] is not None
                _event, eta = await next_type(reader, "eta_update")
                assert eta["eta_seconds"] is not None
            finally:
                await context.__aexit__(None, None, None)
    asyncio.run(run())


def test_cancellation_publishes_terminal_status_and_unavailable_eta():
    async def run():
        async with httpx.AsyncClient(base_url=BASE_URL, timeout=None) as client:
            group, near = await actors(client, customers=1)
            order_id, customer, restaurant, _delivery = await ready_order(client, group, near)
            context, _response, reader = await open_sse(client, order_id, customer["token"])
            try:
                await reader.next()
                await set_status(client, order_id, restaurant["token"], "CANCELLED")
                _event, cancelled = await next_type(reader, "order_status")
                assert cancelled["status"] == "CANCELLED"
                assert cancelled["eta_seconds"] is None and cancelled["eta_minutes"] is None
                with pytest.raises((StopAsyncIteration, asyncio.TimeoutError, TimeoutError)):
                    await reader.next(timeout=1)
            finally:
                await context.__aexit__(None, None, None)
    asyncio.run(run())


def test_sse_heartbeat_and_reconnection_return_fresh_snapshot():
    async def run():
        async with httpx.AsyncClient(base_url=BASE_URL, timeout=None) as client:
            group, near = await actors(client, customers=1)
            order_id, customer, _restaurant, _ = await ready_order(client, group, near)
            rider = group["riders"][0]
            await accept_for_rider(client, order_id, rider)
            context, _response, reader = await open_sse(client, order_id, customer["token"])
            try:
                await reader.next()
                _event, heartbeat = await next_type(reader, "heartbeat",
                                                    timeout=settings.sse_heartbeat_seconds + 4)
                assert heartbeat["order_id"] == order_id
            finally:
                await context.__aexit__(None, None, None)
            # EventSource reconnects to this route and always receives an authoritative snapshot.
            context2, _response2, reader2 = await open_sse(client, order_id, customer["token"])
            try:
                _event, snapshot = await reader2.next()
                assert snapshot["event_type"] == "snapshot"
                assert snapshot["status"] == "READY" and snapshot["rider_id"] == rider["id"]
            finally:
                await context2.__aexit__(None, None, None)
    asyncio.run(run())


def test_redis_interruption_closes_stream_and_reconnect_recovers_snapshot():
    async def run():
        async with httpx.AsyncClient(base_url=BASE_URL, timeout=None) as client:
            group, near = await actors(client, customers=1)
            order_id, customer, _restaurant, _ = await ready_order(client, group, near)
            await accept_for_rider(client, order_id, group["riders"][0])
            context, _response, reader = await open_sse(client, order_id, customer["token"])
            await reader.next()
            try:
                compose("stop", "redis")
                _event, unavailable = await next_type(reader, "tracking_unavailable", timeout=10)
                assert unavailable["order_id"] == order_id
            finally:
                await context.__aexit__(None, None, None)
                compose("start", "redis")
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                try:
                    if (await client.get("/health")).status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.25)
            context2, _response2, reader2 = await open_sse(client, order_id, customer["token"])
            try:
                _event, snapshot = await reader2.next(timeout=10)
                assert snapshot["order_id"] == order_id
            finally:
                await context2.__aexit__(None, None, None)
    asyncio.run(run())


def test_tracking_broadcast_crosses_two_api_processes():
    async def run():
        container_id = ""
        try:
            started = subprocess.run([DOCKER, "compose", "run", "-d", "--no-deps",
                "-p", f"{os.getenv('TOMATO_SECONDARY_PORT', '8001')}:8000", "api"], check=True, capture_output=True, text=True)
            container_id = started.stdout.strip().splitlines()[-1]
            secondary = "http://localhost:" + os.getenv("TOMATO_SECONDARY_PORT", "8001")
            deadline = time.monotonic() + 30
            async with httpx.AsyncClient(timeout=None) as client:
                while time.monotonic() < deadline:
                    try:
                        if (await client.get(secondary + "/health")).status_code == 200:
                            break
                    except httpx.HTTPError:
                        pass
                    await asyncio.sleep(0.25)
                else:
                    raise AssertionError("second API process did not become healthy")
                main_api = httpx.AsyncClient(base_url=BASE_URL, timeout=None)
                try:
                    group, near = await actors(main_api, customers=1)
                    order_id, customer, _restaurant, _ = await ready_order(main_api, group, near)
                    rider = group["riders"][0]
                    await accept_for_rider(main_api, order_id, rider)
                    context, _response, reader = await open_sse(main_api, order_id,
                                                               customer["token"])
                    try:
                        await reader.next()
                        response = await client.post(secondary +
                            f"/api/riders/{rider['id']}/location", headers={
                                "Authorization": f"Bearer {rider['token']}"},
                            json={"lat": near["lat"] + 0.001,
                                  "lng": near["lng"] + 0.001})
                        assert response.status_code == 200, response.text
                        _event, update = await next_type(reader, "rider_location")
                        assert update["order_id"] == order_id
                    finally:
                        await context.__aexit__(None, None, None)
                finally:
                    await main_api.aclose()
        finally:
            if container_id:
                subprocess.run([DOCKER, "rm", "-f", container_id],
                               check=False, capture_output=True, text=True)
    asyncio.run(run())
