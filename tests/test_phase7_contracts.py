"""Evaluator route and actor contract checks against the running API."""
import os

import httpx
import pytest
from pydantic import ValidationError

from app.config import Settings

BASE = os.getenv('TOMATO_BASE_URL', 'http://localhost:8000')


def test_required_evaluator_routes_and_actor_response():
    required = {
        '/api/orders': {'post'}, '/api/orders/{order_id}/status': {'post'},
        '/api/riders/{rider_id}/location': {'post'},
        '/api/riders/{rider_id}/offers/{offer_id}/accept': {'post'},
        '/api/orders/{order_id}': {'get'}, '/api/orders/{order_id}/track': {'get'},
        '/api/riders/{rider_id}/offers': {'get'}, '/api/eval/actors': {'post'},
        '/api/payments/webhook': {'post'}, '/api/support/ask': {'post'},
    }
    with httpx.Client(base_url=BASE, timeout=30) as client:
        spec = client.get('/openapi.json').raise_for_status().json()
        for path, methods in required.items():
            assert methods <= set(spec['paths'][path]), path
        data = client.post('/api/eval/actors', json={'riders': 1, 'restaurants': 1,
            'customers': 1, 'near': {'lat': 12.9716, 'lng': 77.5946},
            'rider_capacity': 2}).raise_for_status().json()
        assert set(data) == {'riders', 'restaurants', 'customers'}
        assert set(data['riders'][0]) == {'id', 'token', 'capacity'}
        assert data['riders'][0]['capacity'] == 2
        for role in ('restaurants', 'customers'):
            assert set(data[role][0]) == {'id', 'token'}


def test_offer_lifetime_cannot_be_changed():
    assert Settings(_env_file=None, offer_ttl_seconds='30').offer_ttl_seconds == 30
    for invalid in (29, 31):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, offer_ttl_seconds=invalid)


def test_idempotent_replay_returns_original_creation_response_after_status_change():
    from uuid import uuid4
    import hashlib
    import hmac
    import json
    import time
    from app.config import settings

    with httpx.Client(base_url=BASE, timeout=30) as client:
        actors = client.post('/api/eval/actors', json={'riders': 0, 'restaurants': 1,
            'customers': 1, 'near': {'lat': 12.97, 'lng': 77.59}}).raise_for_status().json()
        customer, restaurant = actors['customers'][0], actors['restaurants'][0]
        headers = {'Authorization': 'Bearer ' + customer['token'], 'Idempotency-Key': str(uuid4())}
        body = {'restaurant_id': restaurant['id'], 'total': 500, 'currency': 'INR',
                'delivery': {'lat': 12.971, 'lng': 77.591}}
        original = client.post('/api/orders', headers=headers, json=body).raise_for_status().json()
        raw = json.dumps({'id': str(uuid4()), 'type': 'payment.succeeded',
            'data': {'order_id': original['id'], 'amount': 500}}, separators=(',', ':')).encode()
        stamp = str(int(time.time()))
        sig = hmac.new(settings.webhook_secret.encode(), stamp.encode() + b'.' + raw, hashlib.sha256).hexdigest()
        client.post('/api/payments/webhook', content=raw, headers={'Content-Type': 'application/json',
            'X-Signature': f't={stamp},v1={sig}'}).raise_for_status()
        client.post(f"/api/orders/{original['id']}/status", headers={
            'Authorization': 'Bearer ' + restaurant['token']}, json={'status': 'ACCEPTED'}).raise_for_status()
        replay = client.post('/api/orders', headers=headers, json=body).raise_for_status().json()
        assert replay == original
        current = client.get(f"/api/orders/{original['id']}", headers=headers).raise_for_status().json()
        assert current['status'] == 'ACCEPTED' and replay['status'] == 'PLACED'
