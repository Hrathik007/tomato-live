"""Real PostgreSQL/Redis-backed HTTP integration tests for Phase 2.

Requires `docker compose up -d` and ENABLE_EVAL_HOOKS=true in .env.
"""
import hashlib
import hmac
import json
import os
import random
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import httpx

from app.config import settings

BASE_URL = os.getenv("TOMATO_BASE_URL", "http://localhost:8000")
DOCKER = os.getenv("DOCKER_BINARY", "docker")


def actors(client, customers=2, restaurants=2, near=None):
    near = near or {"lat": 12.9716, "lng": 77.5946}
    response = client.post("/api/eval/actors", json={
        "riders": 1, "restaurants": restaurants, "customers": customers,
        "near": near, "rider_capacity": 2,
    })
    assert response.status_code == 200, response.text
    return response.json()


def create_order(client, actor, restaurant, key, total=500, delivery=None):
    return client.post("/api/orders", headers={
        "Authorization": f"Bearer {actor['token']}", "Idempotency-Key": key,
    }, json={"restaurant_id": restaurant["id"], "total": total, "currency": "INR",
             "delivery": delivery or {"lat": 12.972, "lng": 77.595}})


def signed_webhook(client, order_id, event_id, amount=500, timestamp=None, signature_secret=None):
    timestamp = timestamp if timestamp is not None else int(time.time())
    raw = json.dumps({"id": event_id, "type": "payment.succeeded",
                      "data": {"order_id": order_id, "amount": amount}},
                     separators=(",", ":")).encode()
    secret = signature_secret if signature_secret is not None else settings.webhook_secret
    digest = hmac.new(secret.encode(), str(timestamp).encode() + b"." + raw,
                      hashlib.sha256).hexdigest()
    return client.post("/api/payments/webhook", content=raw,
                       headers={"Content-Type": "application/json",
                                "X-Signature": f"t={timestamp},v1={digest}"})


def db_scalar(sql):
    result = subprocess.run(
        [DOCKER, "compose", "exec", "-T", "postgres", "psql", "-U", "tomato",
         "-d", "tomato", "-Atc", sql], check=True, capture_output=True, text=True)
    return result.stdout.strip()


def admin_token():
    result = subprocess.run(
        [DOCKER, "compose", "exec", "-T", "api", "python", "-m", "app.bootstrap_admin"],
        check=True, capture_output=True, text=True)
    return result.stdout.split("Bearer token: ", 1)[1].splitlines()[0]


def test_order_idempotency_scope_and_50_way_concurrency():
    key = "phase2-" + str(uuid4())
    with httpx.Client(base_url=BASE_URL, timeout=30) as client:
        group = actors(client)
        customer, other_customer = group["customers"]
        restaurant, other_restaurant = group["restaurants"]

        missing = client.post("/api/orders", headers={"Authorization":
                                  f"Bearer {customer['token']}"}, json={
            "restaurant_id": restaurant["id"], "total": 500,
            "delivery": {"lat": 12.972, "lng": 77.595}})
        assert missing.status_code == 400

        first = create_order(client, customer, restaurant, key)
        assert first.status_code == 201, first.text
        original = first.json()
        assert {"id", "status", "total"} <= original.keys()
        assert original["status"] == "PLACED" and original["total"] == 500
        repeated = create_order(client, customer, restaurant, key)
        assert repeated.status_code == 201 and repeated.json()["id"] == original["id"]
        conflict = create_order(client, customer, restaurant, key, total=501)
        assert conflict.status_code == 409
        scoped = create_order(client, other_customer, restaurant, key)
        assert scoped.status_code == 201 and scoped.json()["id"] != original["id"]

        concurrent_key = key + "-50"
        def send_once(_):
            with httpx.Client(base_url=BASE_URL, timeout=30) as worker_client:
                response = create_order(worker_client, customer, other_restaurant, concurrent_key)
                return response.status_code, response.json()
        with ThreadPoolExecutor(max_workers=50) as pool:
            results = list(pool.map(send_once, range(50)))
        assert all(code == 201 for code, _ in results)
        assert len({body["id"] for _, body in results}) == 1
        assert db_scalar("SELECT count(*) FROM idempotency_keys "
                         f"WHERE customer_id='{customer['id']}' AND key='{concurrent_key}'") == "1"


def test_order_read_authorization():
    with httpx.Client(base_url=BASE_URL, timeout=20) as client:
        group = actors(client)
        customer, other_customer = group["customers"]
        restaurant, other_restaurant = group["restaurants"]
        order = create_order(client, customer, restaurant, "read-" + str(uuid4())).json()
        def get(actor):
            return client.get(f"/api/orders/{order['id']}", headers={
                "Authorization": f"Bearer {actor['token']}"})
        assert get(customer).status_code == 200
        assert get(restaurant).status_code == 200
        assert client.get(f"/api/orders/{order['id']}", headers={
            "Authorization": f"Bearer {admin_token()}"}).status_code == 200
        assert get(other_customer).status_code == 404
        assert get(other_restaurant).status_code == 404


def test_payment_signature_replay_then_restaurant_accept_ready_outbox():
    with httpx.Client(base_url=BASE_URL, timeout=30) as client:
        near = {"lat": 40 + random.random() * 0.001,
                "lng": -70 + random.random() * 0.001}
        group = actors(client, near=near)
        customer = group["customers"][0]
        restaurant = group["restaurants"][0]
        rider = group["riders"][0]
        ping = client.post(f"/api/riders/{rider['id']}/location", headers={
            "Authorization": f"Bearer {rider['token']}"},
            json=near)
        assert ping.status_code == 200
        order = create_order(client, customer, restaurant, "pay-" + str(uuid4()),
                             delivery={"lat": near["lat"] + 0.0004,
                                       "lng": near["lng"] + 0.0004}).json()
        oid = order["id"]
        status_url = f"/api/orders/{oid}/status"
        restaurant_headers = {"Authorization": f"Bearer {restaurant['token']}"}

        unpaid = client.post(status_url, headers=restaurant_headers,
                             json={"status": "ACCEPTED"})
        assert unpaid.status_code == 409
        forged = signed_webhook(client, oid, "forged-" + str(uuid4()),
                                signature_secret="wrong-secret")
        assert forged.status_code == 401
        expired = signed_webhook(client, oid, "expired-" + str(uuid4()),
                                 timestamp=int(time.time()) - 301)
        assert expired.status_code == 401
        future = signed_webhook(client, oid, "future-" + str(uuid4()),
                                timestamp=int(time.time()) + 301)
        assert future.status_code == 401
        missing_signature = client.post("/api/payments/webhook", content=b"{}")
        assert missing_signature.status_code == 401
        mismatch = signed_webhook(client, oid, "mismatch-" + str(uuid4()), amount=501)
        assert mismatch.status_code == 409

        event_id = "payment-" + str(uuid4())
        valid = signed_webhook(client, oid, event_id)
        assert valid.status_code == 200 and valid.json() == {"received": True, "duplicate": False}
        assert client.get(f"/api/orders/{oid}", headers={
            "Authorization": f"Bearer {customer['token']}"}).json()["status"] == "PLACED"

        def replay(_):
            with httpx.Client(base_url=BASE_URL, timeout=30) as replay_client:
                return signed_webhook(replay_client, oid, event_id)
        with ThreadPoolExecutor(max_workers=20) as pool:
            replays = list(pool.map(replay, range(20)))
        assert all(r.status_code == 200 and r.json()["duplicate"] for r in replays)
        conflict = signed_webhook(client, oid, event_id, amount=501)
        assert conflict.status_code == 409
        assert db_scalar(f"SELECT count(*) FROM payment_events WHERE id='{event_id}'") == "1"

        def accept(_):
            with httpx.Client(base_url=BASE_URL, timeout=30) as accept_client:
                return accept_client.post(status_url, headers=restaurant_headers,
                                          json={"status": "ACCEPTED"})
        with ThreadPoolExecutor(max_workers=10) as pool:
            accepts = list(pool.map(accept, range(10)))
        assert sum(r.status_code == 200 for r in accepts) == 1
        assert sum(r.status_code == 409 for r in accepts) == 9
        invalid = client.post(status_url, headers=restaurant_headers,
                              json={"status": "DELIVERED"})
        assert invalid.status_code == 409
        ready = client.post(status_url, headers=restaurant_headers,
                            json={"status": "READY"})
        assert ready.status_code == 200 and ready.json()["status"] == "READY"
        assert db_scalar(f"SELECT count(*) FROM outbox_events "
                         f"WHERE event_type='dispatch.ready' AND aggregate_id='{oid}'") == "1"
        assert db_scalar(f"SELECT count(*) FROM order_events "
                         f"WHERE order_id='{oid}' AND kind='order.status' AND actor_id='{restaurant['id']}'") == "2"

        # Exercise terminal DELIVERED using the actual worker-created rider offer.
        offers_path = f"/api/riders/{rider['id']}/offers"
        rider_headers = {"Authorization": f"Bearer {rider['token']}"}
        deadline = time.monotonic() + 10
        offers = []
        while time.monotonic() < deadline:
            offers = client.get(offers_path, headers=rider_headers).json()["offers"]
            offers = [offer for offer in offers if offer["order_id"] == oid]
            if offers:
                break
            time.sleep(0.2)
        assert offers, "dispatch worker did not create a rider offer for READY order"
        accepted_offer = client.post(
            f"/api/riders/{rider['id']}/offers/{offers[0]['offer_id']}/accept", headers=rider_headers)
        assert accepted_offer.status_code == 200, accepted_offer.text
        assert client.get(f"/api/orders/{oid}", headers=rider_headers).status_code == 200
        for status in ("PICKED_UP", "DELIVERED"):
            delivered = client.post(status_url, headers=rider_headers, json={"status": status})
            assert delivered.status_code == 200 and delivered.json()["status"] == status
        terminal_delivery = client.post(status_url, headers=rider_headers,
                                        json={"status": "CANCELLED"})
        assert terminal_delivery.status_code == 409


def test_concurrent_webhook_replay_and_terminal_cancellation():
    with httpx.Client(base_url=BASE_URL, timeout=30) as client:
        group = actors(client)
        customer, = group["customers"][:1]
        restaurant = group["restaurants"][0]
        order = create_order(client, customer, restaurant, "concurrent-pay-" + str(uuid4())).json()
        event_id = "concurrent-payment-" + str(uuid4())
        def pay(_):
            with httpx.Client(base_url=BASE_URL, timeout=30) as payment_client:
                return signed_webhook(payment_client, order["id"], event_id)
        with ThreadPoolExecutor(max_workers=20) as pool:
            responses = list(pool.map(pay, range(20)))
        assert all(r.status_code == 200 for r in responses)
        assert sum(not r.json()["duplicate"] for r in responses) == 1
        assert db_scalar(f"SELECT count(*) FROM payment_events WHERE id='{event_id}'") == "1"

        customer_headers = {"Authorization": f"Bearer {customer['token']}"}
        cancelled = client.post(f"/api/orders/{order['id']}/status", headers=customer_headers,
                                json={"status": "CANCELLED"})
        assert cancelled.status_code == 200 and cancelled.json()["status"] == "CANCELLED"
        terminal = client.post(f"/api/orders/{order['id']}/status", headers=customer_headers,
                               json={"status": "ACCEPTED"})
        assert terminal.status_code == 409
