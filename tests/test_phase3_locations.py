"""Black-box location checks against the Compose API, PostgreSQL, and Redis."""
import os
import hashlib
import hmac
import json
import random
import threading
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import httpx

from app.config import settings

BASE_URL = os.getenv("TOMATO_BASE_URL", "http://localhost:8000")
DOCKER = os.getenv("DOCKER_BINARY", "docker")


def compose(*args):
    return subprocess.run([DOCKER, "compose", *args], check=True, capture_output=True,
                          text=True).stdout.strip()


def redis_cli(*args):
    return compose("exec", "-T", "redis", "redis-cli", "--raw", *map(str, args))


def sql_scalar(sql):
    return compose("exec", "-T", "postgres", "psql", "-U", "tomato", "-d", "tomato",
                   "-Atc", sql)


def make_actors(client, riders=1, near=None, capacity=2):
    near = near or {"lat": 10.1234, "lng": 20.1234}
    response = client.post("/api/eval/actors", json={"riders": riders, "restaurants": 1,
        "customers": 1, "near": near, "rider_capacity": capacity})
    assert response.status_code == 200, response.text
    return response.json()


def rider_ping(client, rider, lat, lng, heading=None):
    return client.post(f"/api/riders/{rider['id']}/location",
        headers={"Authorization": f"Bearer {rider['token']}"},
        json={"lat": lat, "lng": lng, "heading": heading})


def order_ready(client, group, delivery, suffix):
    customer, restaurant = group["customers"][0], group["restaurants"][0]
    order_response = client.post("/api/orders", headers={
        "Authorization": f"Bearer {customer['token']}", "Idempotency-Key": suffix},
        json={"restaurant_id": restaurant["id"], "total": 500, "currency": "INR",
              "delivery": delivery})
    assert order_response.status_code == 201, order_response.text
    order = order_response.json()
    timestamp = int(time.time())
    raw = json.dumps({"id": "loc-pay-" + suffix, "type": "payment.succeeded",
        "data": {"order_id": order["id"], "amount": 500}}, separators=(",", ":")).encode()
    signature = hmac.new(settings.webhook_secret.encode(), str(timestamp).encode() + b"." + raw,
                         hashlib.sha256).hexdigest()
    paid = client.post("/api/payments/webhook", content=raw, headers={
        "Content-Type": "application/json", "X-Signature": f"t={timestamp},v1={signature}"})
    assert paid.status_code == 200, paid.text
    restaurant_headers = {"Authorization": f"Bearer {group['restaurants'][0]['token']}"}
    for status in ("ACCEPTED", "READY"):
        changed = client.post(f"/api/orders/{order['id']}/status", headers=restaurant_headers,
                              json={"status": status})
        assert changed.status_code == 200, changed.text
    return order["id"]


def offers_for(client, rider):
    response = client.get(f"/api/riders/{rider['id']}/offers", headers={
        "Authorization": f"Bearer {rider['token']}"})
    assert response.status_code == 200
    return response.json()["offers"]


def wait_for_offer(client, riders, order_id, timeout=12):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for rider in riders:
            for offer in offers_for(client, rider):
                if offer["order_id"] == order_id:
                    return rider, offer
        time.sleep(0.15)
    return None, None


def test_location_http_validation_auth_and_no_postgres_ping_writes():
    with httpx.Client(base_url=BASE_URL, timeout=20) as client:
        group = make_actors(client)
        rider = group["riders"][0]
        other_rider = make_actors(client)["riders"][0]
        row_before = sql_scalar(f"SELECT count(*) FROM rider_locations WHERE rider_id='{rider['id']}'")
        assert row_before == "0", "eval actor should use Redis as its initial location store"
        bad = rider_ping(client, rider, 91, 10)
        assert bad.status_code == 422 and bad.json()["error"]["code"] == "validation_error"
        other = client.post(f"/api/riders/{rider['id']}/location",
            headers={"Authorization": f"Bearer {other_rider['token']}"},
            json={"lat": 10, "lng": 20})
        assert other.status_code == 403
        anon = client.post(f"/api/riders/{rider['id']}/location", json={"lat": 10, "lng": 20})
        assert anon.status_code == 401
        ping = rider_ping(client, rider, 10.125, 20.126, 180)
        assert ping.status_code == 200, ping.text
        assert sql_scalar(f"SELECT count(*) FROM rider_locations WHERE rider_id='{rider['id']}'") == "0"
        geo = redis_cli("GEOPOS", "tomato:riders:geo", rider["id"]).splitlines()
        assert abs(float(geo[1]) - 10.125) < 0.00001
        assert abs(float(geo[0]) - 20.126) < 0.00001
        metadata = redis_cli("HGETALL", f"tomato:rider:{rider['id']}:location").splitlines()
        fields = dict(zip(metadata[::2], metadata[1::2]))
        assert float(fields["heading"]) == 180 and int(fields["updated_at"]) > 0
        score = redis_cli("ZSCORE", "tomato:riders:last_seen", rider["id"])
        assert int(float(score)) == int(fields["updated_at"])


def test_repeated_and_concurrent_location_pings_are_atomic_and_fresh():
    with httpx.Client(base_url=BASE_URL, timeout=30) as client:
        rider = make_actors(client)["riders"][0]
        payloads = [{"lat": 10 + i / 10000, "lng": 20 + i / 10000, "heading": float(i)}
                    for i in range(20)]
        def send(payload):
            with httpx.Client(base_url=BASE_URL, timeout=20) as one:
                return rider_ping(one, rider, **payload)
        with ThreadPoolExecutor(max_workers=20) as pool:
            responses = list(pool.map(send, payloads))
        assert all(response.status_code == 200 for response in responses)
        repeated = rider_ping(client, rider, 10.5, 20.5, 90)
        assert repeated.status_code == 200
        metadata = redis_cli("HGETALL", f"tomato:rider:{rider['id']}:location").splitlines()
        fields = dict(zip(metadata[::2], metadata[1::2]))
        assert (float(fields["lat"]), float(fields["lng"]), float(fields["heading"])) == (10.5, 20.5, 90)
        assert int(float(redis_cli("ZSCORE", "tomato:riders:last_seen", rider["id"]))) == int(fields["updated_at"])


def test_offline_filter_reonline_and_atomic_stale_cleanup():
    with httpx.Client(base_url=BASE_URL, timeout=20) as client:
        rider = make_actors(client)["riders"][0]
        rider_id = rider["id"]
        last_seen_key = "tomato:riders:last_seen"
        stale_ms = int(time.time() * 1000) - 61000
        redis_cli("ZADD", last_seen_key, stale_ms, rider_id)
        # Dispatch's freshness score check excludes stale IDs even before cleanup runs.
        assert redis_cli("ZSCORE", last_seen_key, rider_id)
        assert rider_ping(client, rider, 10.2, 20.2).status_code == 200
        refreshed = int(float(redis_cli("ZSCORE", last_seen_key, rider_id)))
        assert refreshed > stale_ms
        # Race the worker's stale cleanup against fresh pings. Cleanup rechecks
        # the score inside its Lua script, and an update after cleanup re-adds GEO.
        for _ in range(5):
            redis_cli("ZADD", last_seen_key, stale_ms, rider_id)
            barrier = threading.Barrier(2)
            def clean():
                barrier.wait()
                return compose("exec", "-T", "api", "python", "-c",
                    "from app.location import cleanup_stale_locations; cleanup_stale_locations()")
            def ping():
                barrier.wait()
                return rider_ping(client, rider, 10.21, 20.21)
            with ThreadPoolExecutor(max_workers=2) as pool:
                clean_job, ping_job = pool.submit(clean), pool.submit(ping)
                clean_job.result()
                assert ping_job.result().status_code == 200
            assert redis_cli("GEOPOS", "tomato:riders:geo", rider_id)
            assert int(float(redis_cli("ZSCORE", last_seen_key, rider_id))) > stale_ms
        # Make it stale again; worker cleanup atomically removes metadata and GEO.
        redis_cli("ZADD", last_seen_key, stale_ms, rider_id)
        deadline = time.monotonic() + 22
        while time.monotonic() < deadline:
            if not redis_cli("ZSCORE", last_seen_key, rider_id):
                break
            time.sleep(0.25)
        assert not redis_cli("ZSCORE", last_seen_key, rider_id), "worker did not clean stale location"
        assert not redis_cli("GEOPOS", "tomato:riders:geo", rider_id)
        assert redis_cli("EXISTS", f"tomato:rider:{rider_id}:location") == "0"
        assert rider_ping(client, rider, 10.2, 20.2).status_code == 200
        assert redis_cli("GEOPOS", "tomato:riders:geo", rider_id)


def test_dispatch_nearest_capacity_offline_acceptance_and_retry():
    with httpx.Client(base_url=BASE_URL, timeout=30) as client:
        near = {"lat": random.uniform(-40, 40), "lng": random.uniform(-150, 150)}
        group = make_actors(client, riders=3, near=near, capacity=1)
        riders = group["riders"]
        coords = [near,
                  {"lat": near["lat"] + 0.003, "lng": near["lng"] + 0.002},
                  {"lat": near["lat"] - 0.004, "lng": near["lng"] - 0.003}]
        for rider, point in zip(riders, coords):
            response = rider_ping(client, rider, point["lat"], point["lng"])
            assert response.status_code == 200

        first_order = order_ready(client, group, near, "dispatch-near-" + str(uuid4()))
        first_rider, first_offer = wait_for_offer(client, riders, first_order)
        assert first_rider and first_rider["id"] == riders[0]["id"], "nearest rider should get first offer"

        # The first pending offer consumes the nearest rider's single slot.
        second_order = order_ready(client, group,
            {"lat": near["lat"] + 0.0002, "lng": near["lng"] + 0.0002},
            "dispatch-capacity-" + str(uuid4()))
        second_rider, _second_offer = wait_for_offer(client, riders, second_order)
        assert second_rider and second_rider["id"] != riders[0]["id"], "full rider must be skipped"

        # A stale location at accept time cannot create an assignment. The dispatcher
        # then tries the next rider with free capacity in nearest order.
        stale_ms = int(time.time() * 1000) - 61000
        redis_cli("ZADD", "tomato:riders:last_seen", stale_ms, first_rider["id"])
        redis_cli("HSET", f"tomato:rider:{first_rider['id']}:location", "updated_at", stale_ms)
        accepted = client.post(
            f"/api/riders/{first_rider['id']}/offers/{first_offer['offer_id']}/accept",
            headers={"Authorization": f"Bearer {first_rider['token']}"})
        assert accepted.status_code == 409, accepted.text
        retry_rider, _retry_offer = wait_for_offer(client, riders, first_order, timeout=16)
        assert retry_rider and retry_rider["id"] not in {riders[0]["id"], second_rider["id"]}


def test_dispatch_radius_and_redis_failure_returns_service_unavailable():
    with httpx.Client(base_url=BASE_URL, timeout=20) as client:
        rider = make_actors(client)["riders"][0]
        rider_id = rider["id"]
        # A far away lookup must not find this rider in Redis GEO within the configured radius.
        found = redis_cli("GEOSEARCH", "tomato:riders:geo", "FROMLONLAT", 100, 50,
                          "BYRADIUS", 8, "km", "ASC", "COUNT", 1000)
        assert rider_id not in found.splitlines()
        far_group = make_actors(client)
        far_order = order_ready(client, far_group, {"lat": 85, "lng": 170},
                                "dispatch-no-nearby-" + str(uuid4()))
        time.sleep(1.5)
        assert all(offer["order_id"] != far_order for candidate in far_group["riders"]
                   for offer in offers_for(client, candidate))
        # Exercise the actual HTTP error path while PostgreSQL/API remain available.
        compose("stop", "redis")
        try:
            result = rider_ping(client, rider, 10.3, 20.3)
            assert result.status_code == 503, result.text
            assert result.json()["error"]["code"] == "service_unavailable"
        finally:
            compose("start", "redis")
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                if client.get("/health").status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.5)
        assert client.get("/health").status_code == 200
