"""Exercise support fallback against an API configured with an unreachable provider."""
import argparse
import json
import time
from pathlib import Path
from uuid import uuid4

import httpx


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--base-url', required=True)
    parser.add_argument('--output', type=Path, default=Path('work/phase8-fallback.json'))
    args = parser.parse_args()
    with httpx.Client(base_url=args.base_url, timeout=30) as client:
        actors = client.post('/api/eval/actors', json={'riders': 0, 'restaurants': 1,
            'customers': 1, 'near': {'lat': 49, 'lng': 8}}).raise_for_status().json()
        customer, restaurant = actors['customers'][0], actors['restaurants'][0]
        headers = {'Authorization': 'Bearer ' + customer['token']}
        order = client.post('/api/orders', headers={**headers, 'Idempotency-Key': str(uuid4())},
            json={'restaurant_id': restaurant['id'], 'total': 500, 'currency': 'INR',
                  'delivery': {'lat': 49.001, 'lng': 8.001}}).raise_for_status().json()
        start = time.perf_counter()
        response = client.post('/api/support/ask', headers=headers,
                               json={'order_id': order['id'], 'question': 'When will my order arrive?'})
        data = response.raise_for_status().json()
        result = {'http_status': response.status_code,
                  'latency_ms': round((time.perf_counter() - start) * 1000, 1),
                  **{key: data.get(key) for key in ('response_source', 'fallback_reason',
                    'model_tools_called', 'grounded', 'answer', 'facts')}}
    assert result['response_source'] == 'deterministic_fallback', result['response_source']
    assert result['fallback_reason'] == 'provider_unavailable_or_malformed', result['fallback_reason']
    assert result['grounded']
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result))


if __name__ == '__main__':
    main()
