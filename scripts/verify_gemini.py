"""Verify native Gemini tool selection through the real support endpoint.

Requires an isolated evaluation stack with AI enabled. Writes no tokens or keys.
"""
import argparse
import hashlib
import hmac
import json
import os
import time
from pathlib import Path
from uuid import uuid4

import httpx

from app.config import settings


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, default=Path('work/phase7-gemini.json'))
    args = parser.parse_args()
    base = os.getenv('TOMATO_BASE_URL', 'http://localhost:8000')
    near = {'lat': 35.6812, 'lng': 139.7671}
    with httpx.Client(base_url=base, timeout=70) as client:
        group = client.post('/api/eval/actors', json={'riders': 1, 'restaurants': 1,
            'customers': 1, 'near': near, 'rider_capacity': 2}).raise_for_status().json()
        rider, restaurant, customer = (group[k][0] for k in ('riders', 'restaurants', 'customers'))
        def headers(actor):
            return {'Authorization': 'Bearer ' + actor['token']}
        order = client.post('/api/orders', headers={**headers(customer), 'Idempotency-Key': str(uuid4())},
            json={'restaurant_id': restaurant['id'], 'total': 500, 'currency': 'INR',
                  'delivery': {'lat': near['lat'] + .002, 'lng': near['lng'] + .002}}).raise_for_status().json()
        oid = order['id']
        raw = json.dumps({'id': 'verify-' + str(uuid4()), 'type': 'payment.succeeded',
                          'data': {'order_id': oid, 'amount': 500}}, separators=(',', ':')).encode()
        stamp = str(int(time.time()))
        sig = hmac.new(settings.webhook_secret.encode(), stamp.encode() + b'.' + raw, hashlib.sha256).hexdigest()
        client.post('/api/payments/webhook', content=raw, headers={'Content-Type': 'application/json',
            'X-Signature': f't={stamp},v1={sig}'}).raise_for_status()
        for state in ('ACCEPTED', 'READY'):
            client.post(f'/api/orders/{oid}/status', headers=headers(restaurant),
                        json={'status': state}).raise_for_status()
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            offers = client.get(f"/api/riders/{rider['id']}/offers", headers=headers(rider)).raise_for_status().json()['offers']
            offer = next((o for o in offers if o['order_id'] == oid), None)
            if offer:
                client.post(f"/api/riders/{rider['id']}/offers/{offer['offer_id']}/accept",
                            headers=headers(rider)).raise_for_status()
                break
            time.sleep(.25)
        else:
            raise RuntimeError('no offer for verification order')
        client.post(f"/api/riders/{rider['id']}/location", headers=headers(rider),
                    json={'lat': near['lat'] + .001, 'lng': near['lng'] + .001}).raise_for_status()
        results = []
        for question, expected in [('When will my order arrive?', 'get_order_eta'),
                                   ('Where is my rider right now?', 'get_rider_location'),
                                   ('Why is my order late?', 'classify_delay_reason')]:
            start = time.perf_counter()
            response = client.post('/api/support/ask', headers=headers(customer),
                                   json={'order_id': oid, 'question': question})
            elapsed = round((time.perf_counter() - start) * 1000, 1)
            data = response.raise_for_status().json()
            results.append({'question': question, 'http_status': response.status_code, 'latency_ms': elapsed,
                'expected_tool': expected, 'model_tools_called': data.get('model_tools_called'),
                'response_source': data.get('response_source'), 'fallback_reason': data.get('fallback_reason'),
                'answer': data.get('answer'), 'grounded': data.get('grounded'),
                'facts': data.get('facts'), 'delay_classification': data.get('delay_classification')})
        report = {'model': settings.ai_model, 'results': results}
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2, default=str) + '\n')
        print(json.dumps(report, indent=2, default=str))
        if any(r['response_source'] != 'llm_tool_call' or r['expected_tool'] not in
               (r['model_tools_called'] or []) or not r['grounded'] for r in results):
            raise SystemExit('One or more live native tool checks failed; inspect report.')


if __name__ == '__main__':
    main()
