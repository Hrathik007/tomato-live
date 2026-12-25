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
- The evaluator webhook value is configured privately. The sanitized review branch preserves the development sequence with sensitive values removed. The old main branch reference was deleted after backup verification. Historical objects remain accessible by SHA. See [docs/reports/PERFORMANCE.md](../reports/PERFORMANCE.md) and docs/archive/RAILWAY_DEPLOYMENT.md (historical detail archived privately) for verification and deployment limits.

## Azure public verification

The public HTTPS smoke test passed 25 checks with zero failures. It exercised evaluator actors, role restrictions, order idempotency, signed payments, restaurant transitions, Celery dispatch, rider acceptance, delivery and SSE location/ETA events. The exact response contract remains unchanged. See [HTTP results](../reports/data/azure-kr-http.json). The evaluator hook is deliberately enabled for this assessment and should be disabled afterward.

The public rate-limit check sent 130 empty actor requests and observed 117 HTTP 200 responses and 13 HTTP 429 responses, after three earlier requests in that window. The endpoint returned HTTP 200 after the window reset. A privately bootstrapped admin received HTTP 200 from the admin classification endpoint, and a customer received HTTP 403. The 200- and 300-order HTTPS workloads completed with zero final HTTP failures after bounded connection retries. See [performance results](../reports/PERFORMANCE.md).


# Assessment requirement checklist

Source: the original Tomato Live brief supplied with the project. See the contract evidence above for route details and [docs/reports/PERFORMANCE.md](../reports/PERFORMANCE.md) for measured workloads.

| Requirement | Status and evidence |
| --- | --- |
| Public repository, README and architecture | Public repository with the sanitized implementation as default. The old branch reference was deleted after backup verification. |
| Live independent service and OpenAPI | Azure VM and Tailscale Funnel. Public /live, /ready, /docs and /tracking-demo returned 200 on December 25 and the final rehearsal repeated the checks. Future availability depends on credits and service uptime. |
| M1 JWT roles, validation and errors | Actor JWT verification and role and ownership checks in app/auth.py and app/main.py. Pydantic validation and common error handlers. Admin bootstrap is private. |
| M2 State machine and idempotency | Legal transitions, paid acceptance, cancellation rules and customer scoped request hashes. Public replay and conflicting replay verified. |
| M3 Rider locations and offline detection | Redis GEO, atomic updates and 60 second freshness cleanup. Integration coverage in tests/test_phase3_locations.py. |
| M4 Dispatch and capacity | Celery on Redis, transactional outbox, PostgreSQL locks and unique indexes, 30 second offers. Historical 300 order workload and private invariant checks passed. |
| M5 Live tracking and ETA | Authorized SSE snapshot and live location, status and ETA updates. Public lifecycle smoke check passed. |
| M6 Payment webhook | HMAC over timestamp and raw body, replay and amount checks. Exact evaluator signing value retained in private deployment configuration. Public invalid, valid and duplicate checks passed. |
| M7 Grounded AI support | Authorized tool calls and evidence based delay classification. Public Gemini ETA, location and delay calls verified on December 25. Provider fallback verified previously in an isolated API instance. |
| G1 Dispatch race tests | Real PostgreSQL and Redis integration suites, including concurrent accepts and expiration. |
| G2 Simulator | 200 orders and 100 moving riders supported. Public 200 and 300 order workloads previously completed with zero final failures after connection retries. |
| Bonus | Rate limiting and optional surge radius expansion implemented. Two order route batching is not implemented. |
| Exact evaluator hooks | POST /api/eval/actors uses riders, restaurants, customers, near and rider_capacity and returns the required token groups. GET rider offers and signed payment webhook preserve the required routes. |
| Documentation | README, architecture, performance, AI usage, deployment guide and evaluator audit present. |
| Repository timing and commit history | Created December 22, after the brief unlock date. Published commits span December 22 to 25 in Asia/Kolkata. The brief asks for five genuine dates, which is not yet evidenced. |
| Submission | Prepare the public repository URL, live API URL and three line summary in the submission form using the links in README.md. Submission remains with the project owner. |

## Limits and open items

The brief calls for secure hashing of stored passwords. This project stores no passwords and does not implement password login. The original required API contract does not specify a password login route. Evaluator actors supply JWTs.

The old main branch reference was deleted, but historical objects remain accessible by SHA. See [docs/audits/FINAL_SECURITY_AUDIT.md](FINAL_SECURITY_AUDIT.md). The remaining Azure credit balance was not independently confirmed. Budget alerts are delayed and do not stop resources.
