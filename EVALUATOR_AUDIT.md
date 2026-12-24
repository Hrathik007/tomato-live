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

## Implementation differences and limits

- Dispatch uses Redis Streams consumer groups with an outbox and reclaim logic, rather than Celery. Maintenance and expiration run in the worker loop rather than a separate scheduler process. These are functional alternatives; the assessment explicitly names Celery, so confirm acceptance with the evaluator if it checks the stack itself.
- JWTs are issued by the evaluation hook and the admin bootstrap command. There is no password registration or login flow; no user passwords are stored.
- Request correlation IDs and fully structured application logging remain deployment work. The local signed payment endpoint is a simulation, not a payment provider integration.
- The assessment webhook secret was present in older reachable Git blobs. Current tracked files do not contain the configured secret. See the security section in `PERFORMANCE.md` before publishing.
