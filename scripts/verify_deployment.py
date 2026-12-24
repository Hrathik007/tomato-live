"""Verify an isolated evaluator deployment over HTTP without printing credentials.

Set the matching WEBHOOK_SECRET privately in the local environment or .env.
The check creates disposable actors and an order.
"""
import argparse
import hashlib
import hmac
import json
import threading
import time
from uuid import uuid4

import httpx

from app.config import settings


def verify(base_url: str) -> dict:
    checks = {}

    def check(name: str, condition: bool) -> None:
        checks[name] = bool(condition)
        if not condition:
            raise AssertionError(name)

    def auth(actor: dict) -> dict:
        return {"Authorization": "Bearer " + actor["token"]}

    with httpx.Client(base_url=base_url, timeout=35) as client:
        for path in ("/live", "/ready", "/docs", "/tracking-demo"):
            check(path, client.get(path).status_code == 200)

        actors = client.post("/api/eval/actors", json={
            "riders": 1, "restaurants": 1, "customers": 1,
            "near": {"lat": 12.9716, "lng": 77.5946}, "rider_capacity": 2,
        }).raise_for_status().json()
        rider, restaurant, customer = (actors[k][0] for k in ("riders", "restaurants", "customers"))
        check("rider_capacity", rider["capacity"] == 2)
        body = {
            "restaurant_id": restaurant["id"], "total": 250, "currency": "INR",
            "delivery": {"lat": 12.98, "lng": 77.60},
        }
        headers = {**auth(customer), "Idempotency-Key": str(uuid4())}
        check("missing_auth", client.post(
            "/api/orders", json=body, headers={"Idempotency-Key": str(uuid4())}
        ).status_code == 401)
        check("role_restricted", client.post(
            "/api/orders", json=body, headers={**auth(rider), "Idempotency-Key": str(uuid4())}
        ).status_code == 403)
        response = client.post("/api/orders", json=body, headers=headers)
        check("create_order", response.status_code == 201)
        order_id = response.json()["id"]
        replay = client.post("/api/orders", json=body, headers=headers)
        check("idempotency", replay.status_code == 201 and replay.json()["id"] == order_id)
        check("idempotency_conflict", client.post(
            "/api/orders", json={**body, "total": 251}, headers=headers
        ).status_code == 409)

        raw = json.dumps({
            "id": str(uuid4()), "type": "payment.succeeded",
            "data": {"order_id": order_id, "amount": 250},
        }, separators=(",", ":")).encode()
        timestamp = str(int(time.time()))
        signature = hmac.new(
            settings.webhook_secret.encode(), timestamp.encode() + b"." + raw, hashlib.sha256
        ).hexdigest()
        webhook_headers = {
            "Content-Type": "application/json", "X-Signature": f"t={timestamp},v1={signature}",
        }
        check("invalid_webhook_rejected", client.post(
            "/api/payments/webhook", content=raw
        ).status_code == 401)
        check("signed_webhook", client.post(
            "/api/payments/webhook", content=raw, headers=webhook_headers
        ).status_code == 200)
        check("webhook_duplicate", client.post(
            "/api/payments/webhook", content=raw, headers=webhook_headers
        ).json().get("duplicate") is True)

        for state in ("ACCEPTED", "READY"):
            check("restaurant_" + state, client.post(
                f"/api/orders/{order_id}/status", headers=auth(restaurant), json={"status": state}
            ).status_code == 200)

        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            offers = client.get(
                f"/api/riders/{rider['id']}/offers", headers=auth(rider)
            ).raise_for_status().json()["offers"]
            offer = next((item for item in offers if item["order_id"] == order_id), None)
            if offer:
                break
            time.sleep(0.4)
        else:
            raise AssertionError("No dispatch offer")
        check("celery_offer", bool(offer))

        events = []
        stream_errors = []
        ready = threading.Event()

        def read_stream() -> None:
            try:
                with httpx.stream(
                    "GET", base_url + f"/api/orders/{order_id}/track",
                    headers=auth(customer), timeout=40,
                ) as stream:
                    stream.raise_for_status()
                    for line in stream.iter_lines():
                        if line.startswith("data: "):
                            event = json.loads(line[6:])
                            events.append(event.get("event_type"))
                            ready.set()
                            if event.get("status") == "DELIVERED":
                                break
            except Exception as exc:
                stream_errors.append(type(exc).__name__)
                ready.set()

        thread = threading.Thread(target=read_stream, daemon=True)
        thread.start()
        check("sse_snapshot", ready.wait(12) and "snapshot" in events)
        accept = f"/api/riders/{rider['id']}/offers/{offer['offer_id']}/accept"
        check("offer_accept", client.post(accept, headers=auth(rider)).status_code == 200)
        check("accept_replay", client.post(accept, headers=auth(rider)).status_code == 200)
        check("rider_location", client.post(
            f"/api/riders/{rider['id']}/location", headers=auth(rider),
            json={"lat": 12.973, "lng": 77.596, "heading": 45},
        ).status_code == 200)
        deadline = time.monotonic() + 8
        while "eta_update" not in events and time.monotonic() < deadline:
            time.sleep(0.1)
        for state in ("PICKED_UP", "DELIVERED"):
            check("rider_" + state, client.post(
                f"/api/orders/{order_id}/status", headers=auth(rider), json={"status": state}
            ).status_code == 200)
        thread.join(12)
        check("sse_location", "rider_location" in events)
        check("sse_eta", "eta_update" in events)
        check("delivered", client.get(
            f"/api/orders/{order_id}", headers=auth(customer)
        ).json()["status"] == "DELIVERED")

    return {
        "checks": checks, "passed": sum(checks.values()), "failed": len(checks) - sum(checks.values()),
        "sse_event_types": sorted(set(event for event in events if event)),
        "sse_errors": stream_errors,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True)
    args = parser.parse_args()
    print(json.dumps(verify(args.base_url.rstrip("/")), indent=2))


if __name__ == "__main__":
    main()
