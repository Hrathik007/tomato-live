"""Verify Celery recovery and Redis rate limits on a running isolated stack.

Use RATE_LIMIT_EVAL_PER_MINUTE=3 and RATE_LIMIT_WINDOW_SECONDS=2 on the API.
This script stops and restarts dispatch workers in the selected Compose project.
"""
import asyncio
import hashlib
import hmac
import json
import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import httpx
from app.config import settings

BASE = os.getenv('TOMATO_BASE_URL', 'http://localhost:8000')
DOCKER = os.getenv('DOCKER_BINARY', 'docker')


def compose(*args):
    return subprocess.run([DOCKER, 'compose', *args], check=True, capture_output=True,
                          text=True).stdout.strip()


def main():
    empty = {'riders': 0, 'restaurants': 0, 'customers': 0, 'near': {'lat': 12, 'lng': 77}}
    def hit(_):
        return httpx.post(BASE + '/api/eval/actors', json=empty, timeout=20).status_code
    with ThreadPoolExecutor(max_workers=12) as pool:
        codes = list(pool.map(hit, range(12)))
    assert codes.count(200) == 3 and codes.count(429) == 9, codes
    time.sleep(2.2)
    assert hit(0) == 200, 'rate window did not reset'
    time.sleep(2.2)
    with httpx.Client(base_url=BASE, timeout=30) as client:
        near = {'lat': 48.8566, 'lng': 2.3522}
        group = client.post('/api/eval/actors', json={**empty, 'riders': 1,
            'restaurants': 1, 'customers': 1, 'near': near, 'rider_capacity': 2}).raise_for_status().json()
        rider, restaurant, customer = (group[k][0] for k in ('riders', 'restaurants', 'customers'))
        def auth(actor):
            return {'Authorization': 'Bearer ' + actor['token']}
        order = client.post('/api/orders', headers={**auth(customer), 'Idempotency-Key': str(uuid4())},
            json={'restaurant_id': restaurant['id'], 'total': 500, 'currency': 'INR',
                  'delivery': {'lat': 48.8576, 'lng': 2.3532}}).raise_for_status().json()
        oid = order['id']
        raw = json.dumps({'id': str(uuid4()), 'type': 'payment.succeeded',
            'data': {'order_id': oid, 'amount': 500}}, separators=(',', ':')).encode()
        stamp = str(int(time.time()))
        sig = hmac.new(settings.webhook_secret.encode(), stamp.encode() + b'.' + raw, hashlib.sha256).hexdigest()
        client.post('/api/payments/webhook', content=raw, headers={'Content-Type': 'application/json',
            'X-Signature': f't={stamp},v1={sig}'}).raise_for_status()
        compose('stop', 'dispatch-worker')
        try:
            for state in ('ACCEPTED', 'READY'):
                client.post(f'/api/orders/{oid}/status', headers=auth(restaurant),
                            json={'status': state}).raise_for_status()
            time.sleep(2)
            offers = client.get(f"/api/riders/{rider['id']}/offers", headers=auth(rider)).raise_for_status().json()['offers']
            assert not any(o['order_id'] == oid for o in offers)
        finally:
            compose('up', '-d', '--scale', 'dispatch-worker=2', 'dispatch-worker')
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            offers = client.get(f"/api/riders/{rider['id']}/offers", headers=auth(rider)).raise_for_status().json()['offers']
            offer = next((o for o in offers if o['order_id'] == oid), None)
            if offer:
                break
            time.sleep(.25)
        else:
            raise AssertionError('Celery did not recover queued dispatch')
        # Duplicate broker delivery and simultaneous acceptance must remain idempotent.
        compose('exec', '-T', 'api', 'python', '-c',
                "from app.celery_app import dispatch_order; "
                + f"[dispatch_order.apply_async(args=[{oid!r}]) for _ in range(10)]")
        path = f"/api/riders/{rider['id']}/offers/{offer['offer_id']}/accept"
        with ThreadPoolExecutor(max_workers=10) as pool:
            accepted = list(pool.map(lambda _: httpx.post(BASE + path, headers=auth(rider),
                                                          timeout=30).status_code, range(10)))
        assert accepted == [200] * 10, accepted
        assert client.post(path, headers=auth(rider)).status_code == 200
        for state in ('PICKED_UP', 'DELIVERED'):
            client.post(f'/api/orders/{oid}/status', headers=auth(rider),
                        json={'status': state}).raise_for_status()
        assert client.get(f'/api/orders/{oid}', headers=auth(customer)).json()['status'] == 'DELIVERED'
    result = {'rate_limit_successes': 3, 'rate_limit_429s': 9, 'window_reset': True,
              'celery_worker_restart_recovered': True, 'duplicate_dispatch_tasks': 10,
              'concurrent_idempotent_accepts': 10, 'delivered': True}
    Path('work').mkdir(exist_ok=True)
    Path('work/phase8-celery-rate-limit.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result))


if __name__ == '__main__':
    main()
