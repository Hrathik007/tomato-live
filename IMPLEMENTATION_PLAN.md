# Tomato Live implementation plan

## Current baseline

The repository already has a working-shape FastAPI modular monolith: PostgreSQL is authoritative for orders and offers, Redis stores rider GEO positions and carries dispatch messages, and a separate worker performs dispatch. Required route names are implemented in `app/main.py`. This plan keeps those public contracts stable while moving toward the requested maintainable layout in small, reviewable phases.

## Proposed package layout

```text
app/
  main.py
  core/       # configuration, auth/security, database, Redis, errors
  api/        # route modules; preserve current paths and payloads
  models/     # SQLAlchemy models and enums
  schemas/    # Pydantic request and response types
  repositories/ # focused persistence queries where useful
  services/   # order, dispatch, location, payment, tracking, ETA
  workers/    # dispatch consumer and scheduled maintenance
  ai/         # grounded support tools and deterministic fallback
migrations/   # Alembic revisions (existing location retained)
tests/        # unit and real PostgreSQL/Redis integration tests
scripts/      # HTTP simulator
```

Avoid moving modules until imports and tests can be changed together. Do not introduce Celery until a phase replaces the current Redis Streams worker with equivalent durable retry/recovery behavior.

## Data model and invariants

- `actors`: stable IDs, role, rider capacity. JWT subject resolves to this database row.
- `orders`: customer, restaurant, amount/currency, status, payment state, delivery coordinates, assigned rider, dispatch retry state.
- `idempotency_keys`: key, customer, canonical request hash, resulting order; unique key prevents concurrent duplicate creation.
- Live current location/freshness are in Redis GEO, per-rider metadata hashes, and a last-seen sorted set. PostgreSQL `rider_locations` remains available for future periodic snapshots; API pings do not write it.
- `offers`: order/rider, state, creation and expiry timestamps; unique `(order_id, rider_id)` prevents repeat offers to the same rider.
- `payment_events`: unique provider event ID makes webhook processing replay-safe.
- `order_events`: durable status and dispatch history. A transactional outbox is a planned improvement before swapping queue technology.

PostgreSQL row locks serialize dispatch and acceptance. Use lock order `order -> offer -> rider`; rider locks serialize capacity checks across concurrent orders. Assignment is stored on the order in the same transaction that accepts the offer. The current order row is the capacity source of truth; a denormalized rider load counter requires a migration and reconciliation strategy before adoption.

## Phases

1. **Setup, database, auth, evaluation actors:** document current baseline, make evaluation-hook configuration match the requested env name, retain migration-owned schema, and add focused auth/contract coverage.
2. **Orders and payments:** customer-scoped idempotency, safe state transitions/history, payment replay detection, transactional dispatch outbox, and real integration coverage.
3. **Locations:** atomic Redis location ingestion, server-time ordering, freshness, stale cleanup, and offline behavior.
4. **Dispatch:** queue/outbox durability, offer expiry/recovery, lock and capacity race tests.
5. **Tracking:** SSE contract, snapshot/reconnect behavior, ETA validation.
6. **Support:** exact named grounded tools and provider-configurable LLM with deterministic fallback.
7. **Tests and simulator:** real PostgreSQL/Redis race coverage and HTTP-based configurable load reporting.
8. **Deployment and optional bonuses:** Railway instructions, runtime readiness, then rate limiting/batching only after invariants pass.

## Phase 1 decisions and verification

Authentication currently uses signed, expiring JWT bearer tokens issued by the evaluator hook and bootstrap-admin command; there is no public password login contract in the assessment. Do not add an unauthenticated account-creation surface. The evaluation actor route must be disabled by default and enabled with `ENABLE_EVAL_HOOKS=true` when needed. Run focused checks and record actual outcomes; do not claim production readiness based on code inspection alone.

### Execution status (2026-12-22)

- Completed: Python 3.12.16 and project `.venv` installed; explicit Pydantic dependency added; package discovery configured; Docker Desktop 4.103.0 running with Docker Engine 29.10.2 (linux/arm64) and Compose 5.8.1; PostgreSQL 16 and Redis 7 healthy; Alembic revision `0001_initial` applied; API running; `/health` and `/docs` returned HTTP 200.
- Fixed discovered setup defects: setuptools rejected editable installs due to flat-layout `app` and `migrations`; package discovery now explicitly includes `app*`. Compose originally passed localhost DB/Redis addresses inside containers; API and worker now use Compose service hostnames.
- Eval hook: process configuration defaults disabled, accepts `ENABLE_EVAL_HOOKS`, and keeps the legacy `EVAL_ACTORS_ENABLED` alias. With the hook set false, live HTTP returned 404 and the standard error envelope. Re-enabled for challenge development.
- Integration coverage: `pytest tests/test_phase1_runtime.py -v` completed with 3 passed, 0 failed. It verifies default-off plus env aliases, exact actor response shapes, usable role tokens and rider-only authorization including admin denial, request validation/error shape, stored rider capacity, Redis GEO initialization near supplied coordinates, and real location ingestion.
- The first integration run was 2 passed, 1 failed because the test compared Redis GEO coordinates as exact decimal strings. Redis GEO quantizes coordinates; the assertion was corrected to use a 0.00001-degree tolerance. The subsequent complete run passed 3/3.
- Phase 1 was completed and verified before the user approved Phase 2.

### Phase 2 execution status (approved; 2026-12-22)

- Order writes use `Decimal`, require customer JWT and Idempotency-Key, validate restaurant and coordinates, and return `id/status/total`. Idempotency is scoped to `(customer_id, key)` with canonical request hash and PostgreSQL composite primary key. The insert/flush/commit race path rolls back and returns the committed order only when the hash matches.
- Status transitions lock the order row. Restaurants must own the order and payment must succeed before `ACCEPTED` or `READY`; only the assigned rider can pick up/deliver. Transitions record actor and timestamp in `order_events`. READY inserts a durable `dispatch.ready` outbox row in the same transaction.
- Redis Streams remains the queue. Worker relays locked outbox rows to the consumer group and marks them published; at-least-once relay duplicates are safe because order and pending-offer state are authoritative. The worker still recovers Redis pending messages and scans due READY orders.
- Webhook verifies HMAC against exact raw bytes, constant-time signature comparison, and configurable past/future timestamp tolerance. It locks the order, validates amount/state and stores unique event ID plus canonical payload fingerprint transactionally. Replays are acknowledged; changed payload for an existing ID returns 409. Payment success does not advance the order status.
- Migration `0002_phase2` applied successfully to the running PostgreSQL 16 container.
- Combined Phase 1+2 integration suite: `pytest tests/test_phase1_runtime.py tests/test_phase2_orders_payments.py -v` => **7 passed, 0 failed** in 5.49s. Phase 2 includes a 50-request simultaneous order-key race, concurrent webhook replay, concurrent status transition, role-scoped reads, payment signature/replay cases, READY outbox count, and offer-to-delivery terminal flow. Real API examples returned 201 for order creation, 200 for a valid webhook, and 200 for restaurant acceptance.
- Iteration failures and fixes: a payment replay test first timed out because synchronous SQL was running in an `async` webhook handler and blocked the event loop while waiting on PostgreSQL row locks; DB work now runs in a worker thread with its own Session. A 50-request race exposed a unique violation during `flush` outside the conflict handler; the entire insert/flush/event/commit sequence is now covered. The end-to-end READY test initially lacked a PostgreSQL rider location row; adding an actual authenticated ping made the online-rider precondition explicit. Historical test riders also caused nearest-rider ties, so the lifecycle test now uses a random isolated coordinate to reliably assert the created offer belongs to its rider.
- Phase 2 was complete and verified before the user approved Phase 3.

### Phase 3 execution status (approved; 2026-12-22)

- Rider location updates use one atomic Redis Lua script to update GEO coordinates, heading/coordinate metadata, and last-seen together. Timestamps come from Redis server time; the current request schema has no client timestamp, so clients cannot submit out-of-order timestamps.
- Per-ping PostgreSQL writes were removed. Eval actor initialization uses the same Redis location service. SSE snapshots, ETA/support answers, and admin delay classification read current Redis snapshots.
- Dispatch searches nearest-first within `DISPATCH_RADIUS_KM` and `DISPATCH_CANDIDATE_LIMIT` (default 1,000), rejects stale last-seen scores before database work, locks eligible rider rows in one ordered query, and reads active assignment/pending-offer counts through grouped queries. Empty, offline, full-capacity, and Redis-unavailable paths fail safely. Offer acceptance rechecks freshness; stale acceptance is rejected and retried. Existing assignments remain assigned when a rider goes offline.
- A worker cleanup loop removes stale last-seen, GEO, and metadata entries. Lua rechecks last-seen scores before deletion, so a concurrent fresh ping is preserved or re-adds the location. Location Pub/Sub is emitted only to channels of orders assigned to that rider.
- Added `tests/test_phase3_locations.py` for actual HTTP auth/validation, Redis GEO accuracy and atomic metadata, repeated/concurrent pings, no PostgreSQL per-ping writes, offline cleanup/re-online and cleanup races, nearest-first/capacity/stale acceptance, no-nearby behavior, and Redis-unavailable HTTP responses.
- Added `scripts/benchmark_locations.py` for authenticated HTTP bursts at five-second target intervals, 100 and 1,000 riders, adjustable duration/concurrency, Redis memory, and PostgreSQL location-table write counters.
- Actual benchmark run (local Docker Compose, 15-second scheduled window, concurrency cap 100): 100 riders made 300 ping attempts over 3 bursts at 5-second starts; 299 succeeded and 1 connection closed without an HTTP response; p50/p95/p99 latency was 498/773/885 ms; burst durations were 0.52/0.81/0.97 seconds. 1,000 riders made 3,000 attempts over 3 bursts at 5-second starts; all succeeded; p50/p95/p99 latency was 3,638/6,569/7,415 ms; burst durations were 3.38/9.17/6.17 seconds. This is a local development measurement, not a production capacity claim.
- PostgreSQL `rider_locations` insert+update stats remained 16 before and after the benchmark, confirming no per-ping table writes in this run. Redis used memory was 2,266,608 bytes after the run. The generated JSON report is `work/phase3-location-benchmark-final.json`.
- Final combined suite: `pytest tests/test_phase1_runtime.py tests/test_phase2_orders_payments.py tests/test_phase3_locations.py -v` => **12 passed, 0 failed in 33.14s** against the running API, PostgreSQL, and Redis. Includes the cleanup/ping race and actual no-nearby dispatch assertions. API health returned `{"status":"ok"}` and `/docs` returned HTTP 200 after rebuild.
- Phase 3 is complete and verified. Stop here and wait for explicit approval before Phase 4.
- Known limitation: Redis holds live location state; this phase does not add periodic PostgreSQL snapshots. Redis persistence/backup and operational monitoring need production configuration. The benchmark uses a local single API container and must not be extrapolated to production traffic.

## Known scope limits

Current dispatch uses Redis Streams rather than Celery; support is deterministic rather than LLM-backed; Railway deployment has not been verified. These remain explicit later-phase work.
