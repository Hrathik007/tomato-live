"""Challenge traffic harness: create 200 paid READY orders and 100 moving riders."""
import asyncio
import hashlib
import hmac
import json
import os
import random
import time

import httpx

BASE = os.getenv("BASE_URL", "http://localhost:8000")
SECRET = os.getenv("WEBHOOK_SECRET", "replace-with-a-private-webhook-secret")
CENTER = {"lat": 12.9716, "lng": 77.5946}


def auth(token):
    return {"Authorization": "Bearer " + token}


async def main():
    async with httpx.AsyncClient(base_url=BASE, timeout=20) as client:
        actors = (await client.post("/api/eval/actors", json={
            "riders": 100, "restaurants": 2, "customers": 200,
            "near": CENTER, "rider_capacity": 2})).raise_for_status().json()
        riders, restaurants, customers = actors["riders"], actors["restaurants"], actors["customers"]
        stop = asyncio.Event()

        async def move_riders():
            while not stop.is_set():
                for start in range(0, len(riders), 20):
                    batch = riders[start:start + 20]
                    await asyncio.gather(*[client.post(
                        f"/api/riders/{r['id']}/location", headers=auth(r["token"]), json={
                            "lat": CENTER["lat"] + random.uniform(-0.012, 0.012),
                            "lng": CENTER["lng"] + random.uniform(-0.012, 0.012),
                            "heading": random.randrange(360)}) for r in batch])
                try:
                    await asyncio.wait_for(stop.wait(), timeout=5)
                except asyncio.TimeoutError:
                    pass

        mover = asyncio.create_task(move_riders())
        await asyncio.sleep(0.2)

        async def create_ready(i):
            order = (await client.post("/api/orders", headers={
                **auth(customers[i]["token"]), "Idempotency-Key": f"sim-{time.time_ns()}-{i}"}, json={
                    "restaurant_id": restaurants[i % 2]["id"], "total": 249 + i % 500,
                    "currency": "INR", "delivery": {
                        "lat": CENTER["lat"] + random.uniform(-0.02, 0.02),
                        "lng": CENTER["lng"] + random.uniform(-0.02, 0.02)}})).raise_for_status().json()
            raw = json.dumps({"id": f"sim-payment-{i}-{order['id']}",
                              "type": "payment.succeeded", "data": {
                                  "order_id": order["id"], "amount": order["total"]}},
                             separators=(",", ":")).encode()
            timestamp = str(int(time.time()))
            signature = hmac.new(SECRET.encode(), timestamp.encode() + b"." + raw,
                                 hashlib.sha256).hexdigest()
            (await client.post("/api/payments/webhook", content=raw, headers={
                "Content-Type": "application/json",
                "X-Signature": f"t={timestamp},v1={signature}"})).raise_for_status()
            (await client.post(f"/api/orders/{order['id']}/status", headers=auth(
                restaurants[i % 2]["token"]), json={"status": "READY"})).raise_for_status()
            return order["id"]

        orders = await asyncio.gather(*(create_ready(i) for i in range(200)))
        accepted = set()
        deadline = time.monotonic() + 120
        while len(accepted) < len(orders) and time.monotonic() < deadline:
            async def accept_for(rider):
                offers = (await client.get(f"/api/riders/{rider['id']}/offers",
                                           headers=auth(rider["token"]))).json()["offers"]
                for offer in offers:
                    result = await client.post(
                        f"/api/riders/{rider['id']}/offers/{offer['offer_id']}/accept",
                        headers=auth(rider["token"]))
                    if result.status_code == 200:
                        accepted.add(offer["order_id"])
            await asyncio.gather(*(accept_for(rider) for rider in riders))
            if len(accepted) < len(orders):
                await asyncio.sleep(1)
        stop.set()
        await mover
        print(f"Created {len(orders)} paid READY orders; accepted {len(accepted)} rider offers.")
        if len(accepted) != len(orders):
            print("Some orders remained unassigned; inspect worker logs and configured dispatch radius.")


if __name__ == "__main__":
    asyncio.run(main())

