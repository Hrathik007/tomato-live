# Evaluator contract audit

Source: the original assessment text supplied with this project, section 3 and sections 5–15. The HTTP contract test in `tests/test_phase7_contracts.py` checks all required paths and the exact actor response keys against the running API. The earlier integration suites exercise their behavior against PostgreSQL and Redis.

| Contract | Implementation and verification |
| --- | --- |
| `POST /api/orders` | Customer JWT, required `Idempotency-Key`, request fingerprint and original response snapshot, 201 and `id`, `status`, `total`; conflicting reuse returns 409. Phase 2 checks concurrent requests; Phase 7 checks replay after a state change. Legacy keys without a stored snapshot return the current order because the original response was never saved. |
| `POST /api/orders/{id}/status` | Authorized state transitions, paid-before-acceptance, rider ownership for pickup/delivery, cancellation and capacity release. Phase 2/4 checks. |
| `POST /api/riders/{id}/location` | Rider JWT, own ID, validated coordinates, Redis GEO and freshness; Phase 3/5 checks. |
| `POST /api/riders/{id}/offers/{offerId}/accept` | Rider ownership, PostgreSQL row locks, database-clock expiry and capacity checks; Phase 4 concurrency/expiry tests. A replay of an already accepted offer is idempotent and does not create another assignment. |
| `GET /api/orders/{id}` | Resource authorization; order response includes `id`, `status`, `total`. Phase 2 checks. |
| `GET /api/orders/{id}/track` | Authorized SSE snapshot, status, assignment, location, ETA, offline and heartbeat; reconnect and cross-process tests in Phase 5. |
| `GET /api/riders/{id}/offers` | Rider-scoped pending, unexpired offers; response contains `offers` with `offer_id` and `order_id`. Phase 4 checks. |
| `POST /api/eval/actors` | Hook off by default; enabled in evaluation mode. Exact response groups `riders`, `restaurants`, `customers`; rider items contain `id`, `token`, `capacity`, other items `id`, `token`. Initial GPS is near the supplied coordinates. Phase 1 checks. |
| `POST /api/payments/webhook` | Raw-body HMAC-SHA256 `X-Signature: t=...,v1=...`, timestamp tolerance, amount and event replay validation; Phase 2 tests valid, forged, stale and concurrent requests. Set the exact evaluator secret in the environment. |
| `POST /api/support/ask` | `order_id`, `question`; grounded answer and source metadata, resource-scoped allowlisted tools `get_order_status`, `get_rider_location`, `get_order_eta`, `get_order_timeline`, `classify_delay_reason`. Phase 6 tests and Phase 7 live Gemini checks. |
| `/docs` and errors | OpenAPI is available; errors use `error.code`, `error.message`, and `error.details`. Validation tests cover malformed inputs. |

## Implementation and limits

- The assessment explicitly names Celery, a Celery queue and a worker startup command. The default runtime now uses Celery with Redis. A separate maintenance process relays outbox events and handles expiry and recovery.
- The assessment requests secure password hashing for stored passwords. This implementation stores no passwords and provides evaluator-issued JWTs plus an admin bootstrap command. Password registration and login endpoints are not implemented.
- Structured request correlation logs include request ID, order ID where available, route, status and duration. Dispatch logs include the job ID. Logs omit request bodies and credentials.
- Redis-backed rate limiting is implemented. Optional surge-aware dispatch expands the radius based on actual demand and available slots. Multi-order route batching and route-aware ETA remain deferred.
- The evaluator webhook value is configured privately. The sanitized review branch preserves the development sequence with sensitive values removed. The old main branch reference was deleted after backup verification. Historical objects remain accessible by SHA. See [PERFORMANCE.md](PERFORMANCE.md) and [RAILWAY_DEPLOYMENT.md](RAILWAY_DEPLOYMENT.md) for verification and deployment limits.

## Azure public verification

The public HTTPS smoke test passed 25 checks with zero failures. It exercised evaluator actors, role restrictions, order idempotency, signed payments, restaurant transitions, Celery dispatch, rider acceptance, delivery and SSE location/ETA events. The exact response contract remains unchanged. See [HTTP results](work/azure-kr-http.json). The evaluator hook is deliberately enabled for this assessment and should be disabled afterward.

The public rate-limit check sent 130 empty actor requests and observed 117 HTTP 200 responses and 13 HTTP 429 responses, after three earlier requests in that window. The endpoint returned HTTP 200 after the window reset. A privately bootstrapped admin received HTTP 200 from the admin classification endpoint, and a customer received HTTP 403. The 200- and 300-order HTTPS workloads completed with zero final HTTP failures after bounded connection retries. See [performance results](PERFORMANCE.md).
