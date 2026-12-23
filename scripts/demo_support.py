"""Create disposable local orders and print sanitized grounded-support examples.

Requires a local Docker Compose stack, ENABLE_EVAL_HOOKS=true, and .env values matching
the Compose stack. The report includes no bearer tokens, API keys, or customer contact data.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import time
from uuid import uuid4
from pathlib import Path

import httpx

from app.config import settings


def actors(client: httpx.Client, riders: int, customers: int = 1) -> tuple[dict, dict]:
    # Keep this demo isolated from riders and assignments left by prior local runs.
    salt = uuid4().int
    near = {"lat": -55 + (salt % 1_100_000) / 10_000,
            "lng": -170 + ((salt >> 20) % 3_400_000) / 10_000}
    response = client.post("/api/eval/actors", json={"riders": riders,
        "restaurants": 1, "customers": customers, "near": near, "rider_capacity": 3})
    response.raise_for_status()
    return response.json(), near


def create_order(client: httpx.Client, group: dict, near: dict,
                 delivery_delta: float = 0.003) -> tuple[str, dict]:
    customer, restaurant = group["customers"][0], group["restaurants"][0]
    key = "phase6-demo-" + str(time.time_ns())
    response = client.post("/api/orders", headers={
        "Authorization": f"Bearer {customer['token']}", "Idempotency-Key": key},
        json={"restaurant_id": restaurant["id"], "total": 485, "currency": "INR",
              "delivery": {"lat": near["lat"] + delivery_delta,
                           "lng": near["lng"] + delivery_delta}})
    response.raise_for_status()
    return response.json()["id"], customer


def pay(client: httpx.Client, order_id: str) -> None:
    timestamp = int(time.time())
    raw = json.dumps({"id": "pay-demo-" + order_id, "type": "payment.succeeded",
        "data": {"order_id": order_id, "amount": 485}}, separators=(",", ":")).encode()
    signature = hmac.new(settings.webhook_secret.encode(), str(timestamp).encode() + b"." + raw,
                         hashlib.sha256).hexdigest()
    result = client.post("/api/payments/webhook", content=raw, headers={
        "Content-Type": "application/json", "X-Signature": f"t={timestamp},v1={signature}"})
    result.raise_for_status()


def status(client: httpx.Client, order_id: str, actor: dict, value: str) -> None:
    response = client.post(f"/api/orders/{order_id}/status",
        headers={"Authorization": f"Bearer {actor['token']}"}, json={"status": value})
    response.raise_for_status()


def support(client: httpx.Client, order_id: str, customer: dict,
            question: str, label: str) -> dict:
    response = client.post("/api/support/ask",
        headers={"Authorization": f"Bearer {customer['token']}"},
        json={"order_id": order_id, "question": question})
    response.raise_for_status()
    result = response.json()
    facts = result.get("facts", {})
    return {"scenario": label, "question": question,
            "actual_order_state": {"order_id": result.get("order_id"),
                                   "status": result.get("status"),
                                   "payment_status": facts.get("payment_status"),
                                   "rider_assigned": facts.get("rider_assigned")},
            "tools_called": result.get("tools_called", []),
            "sanitized_tool_results": {"rider_location": facts.get("rider_location"),
                "rider_online": facts.get("rider_online"), "eta_seconds": facts.get("eta_seconds"),
                "eta_available": facts.get("eta_available")},
            "answer": result.get("answer"),
            "delay_classification": result.get("delay_classification"),
            "response_source": result.get("response_source"),
            "fallback_reason": result.get("fallback_reason")}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--output", default="work/phase6-support-demo.json")
    parser.add_argument("--offline-wait-seconds", type=int,
                        default=settings.location_offline_seconds + 20)
    args = parser.parse_args()
    report = {"environment": "local development only", "live_llm_enabled": settings.ai_enabled,
              "scenarios": []}
    with httpx.Client(base_url=args.base_url, timeout=30) as client:
        delivery_group, near = actors(client, riders=1, customers=2)
        no_rider_group, no_rider_near = actors(client, riders=0)

        pending_id, pending_customer = create_order(client, no_rider_group, no_rider_near)
        report["scenarios"].append(support(client, pending_id, pending_customer,
            "Is my payment confirmed?", "order placed, awaiting payment"))

        accepted_id, accepted_customer = create_order(client, no_rider_group, no_rider_near)
        pay(client, accepted_id)
        status(client, accepted_id, no_rider_group["restaurants"][0], "ACCEPTED")
        report["scenarios"].append(support(client, accepted_id, accepted_customer,
            "Has the restaurant accepted my order?", "restaurant accepted"))

        ready_id, ready_customer = create_order(client, no_rider_group, no_rider_near)
        pay(client, ready_id)
        status(client, ready_id, no_rider_group["restaurants"][0], "ACCEPTED")
        status(client, ready_id, no_rider_group["restaurants"][0], "READY")
        report["scenarios"].append(support(client, ready_id, ready_customer,
            "Why has my ready order not been assigned?", "ready, no rider assigned"))

        rider = delivery_group["riders"][0]
        assigned_id, assigned_customer = create_order(client, delivery_group, near)
        pay(client, assigned_id)
        status(client, assigned_id, delivery_group["restaurants"][0], "ACCEPTED")
        status(client, assigned_id, delivery_group["restaurants"][0], "READY")
        deadline = time.monotonic() + 45
        offer = None
        while time.monotonic() < deadline and not offer:
            result = client.get(f"/api/riders/{rider['id']}/offers",
                headers={"Authorization": f"Bearer {rider['token']}"})
            result.raise_for_status()
            offer = next((row for row in result.json()["offers"]
                          if row["order_id"] == assigned_id), None)
            if not offer:
                time.sleep(0.25)
        if not offer:
            raise RuntimeError("No rider offer arrived before the demo timeout")
        accepted = client.post(f"/api/riders/{rider['id']}/offers/{offer['offer_id']}/accept",
            headers={"Authorization": f"Bearer {rider['token']}"})
        accepted.raise_for_status()
        client.post(f"/api/riders/{rider['id']}/location",
            headers={"Authorization": f"Bearer {rider['token']}"}, json=near).raise_for_status()
        report["scenarios"].append(support(client, assigned_id, assigned_customer,
            "Where is my rider and is the rider online?", "rider assigned and travelling to restaurant"))

        status(client, assigned_id, rider, "PICKED_UP")
        report["scenarios"].append(support(client, assigned_id, assigned_customer,
            "Has my food been picked up?", "food picked up and travelling to customer"))

        # Let the configured stale-location sweeper remove the last GPS point.
        time.sleep(max(settings.location_offline_seconds + 2, args.offline_wait_seconds))
        report["scenarios"].append(support(client, assigned_id, assigned_customer,
            "Is my rider online?", "rider offline after stale-location timeout"))

        status(client, assigned_id, rider, "DELIVERED")
        report["scenarios"].append(support(client, assigned_id, assigned_customer,
            "Has my order been delivered?", "order delivered"))

    path = Path(args.output)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))
    print(f"Sanitized report written to {path}")


if __name__ == "__main__":
    main()
