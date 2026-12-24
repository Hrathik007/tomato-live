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
- `offers`: order/rider, state, creation and expiry timestamps; unique `(order_id, rider_id)` prevents repeat offers to the same rider, and a partial unique index enforces one pending offer per order.
- `order_assignments`: active assignment ledger with one unreleased assignment per order; rider capacity includes active assignments and live pending offers.
- `payment_events`: unique provider event ID makes webhook processing replay-safe.
- `order_events`: durable status and dispatch history. The transactional outbox stores committed dispatch/tracking events until a Redis publish succeeds.

PostgreSQL row locks and partial unique indexes serialize dispatch and acceptance. Acceptance lock order is `order -> offer -> rider`; rider locks serialize capacity checks across concurrent orders. The order's `rider_id` records the current owner, while `order_assignments` is the active capacity ledger. No denormalized rider load counter is used.

## Phases

1. **Setup, database, auth, evaluation actors:** document current baseline, make evaluation-hook configuration match the requested env name, retain migration-owned schema, and add focused auth/contract coverage.
2. **Orders and payments:** customer-scoped idempotency, safe state transitions/history, payment replay detection, transactional dispatch outbox, and real integration coverage.
3. **Locations:** atomic Redis location ingestion, server-time ordering, freshness, stale cleanup, and offline behavior.
4. **Dispatch (completed):** queue/outbox durability, offer expiry/recovery, and lock/capacity race tests.
5. **Tracking (completed):** SSE contract, snapshot/reconnect behavior, dynamic ETA, offline transitions, and realtime load reporting.
6. **Support:** exact named grounded tools and provider-configurable LLM with deterministic fallback.
7. **Tests and simulator:** additional real PostgreSQL/Redis race coverage and HTTP-based configurable load reporting; investigate location p95 and transient connection failures at higher load.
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
- Known limitation: Redis holds live location state; this phase does not add periodic PostgreSQL snapshots. Redis persistence/backup and operational monitoring need production configuration. The benchmark uses a local single API container and must not be extrapolated to production traffic.

### Phase 4 execution status (approved; 2026-12-23)

- Reviewed the Phase 3 working diff, confirmed `.env` is ignored and not committed, and created local commit `e4f04d1 feat: implement Redis GEO location ingestion and rider offline detection` before Phase 4 changes. No push or deployment was performed.
- Added migration `0003_phase4_dispatch_safety`: uppercase offer states, valid state/expiry checks, one pending offer per order, one unreleased assignment per order, and `dispatch_attempts`. Existing offers and orders were converted/backfilled in the migration. PostgreSQL 16 applied revision `0003_phase4` successfully.
- Added durable `order_assignments` records. A pending offer reserves a rider capacity slot; accepting converts that reservation into an active assignment in the same database transaction. Delivery/cancellation releases that assignment once. PostgreSQL partial unique indexes are the final guard against duplicate active assignments.
- Dispatch and offer acceptance use PostgreSQL row locks, with consistent acceptance order `order -> offer -> rider`; rider locks serialize different orders targeting the same rider. The database clock checks offer expiry after the order lock has been acquired. Acceptance is idempotent for the winning rider and conflicts for expired, cancelled, stale/offline, or over-capacity offers.
- Added due-order retry scheduling with bounded exponential delays (2–60 seconds by default), `FOR UPDATE SKIP LOCKED` for two or more workers, Redis Streams pending-message reclamation, bounded poison-message retries and dead-lettering, and durable outbox relay for tracking events. Redis publication failure leaves outbox rows unpublished for later retry.
- Added `tests/test_phase4_dispatch.py`. Final Phase 4 focused run: **14 passed, 0 failed** against live HTTP, PostgreSQL, Redis, and two Compose dispatch worker instances. Coverage includes concurrent duplicate acceptance, capacity reservations and release, multiple riders/orders, 30-second expiration, database-clock lock waits, expiration/acceptance and cancellation/acceptance races, offline riders, duplicate dispatch events, worker crash before acknowledgement and XAUTOCLAIM recovery, retry backoff, dead-lettering, and Redis outage/outbox recovery. The first full attempt exposed a worker syntax error and was corrected; the final full focused run passed.
- Stress execution: `PYTHONPATH=. .venv/bin/python scripts/stress_dispatch.py --orders 300 --duration-seconds 120 --drain-seconds 60 --output work/phase4-dispatch-stress.json`. Two real 120-second runs created, readied, assigned, and delivered all 300 orders. The detailed second run used 100 riders, 5-second GPS updates, two workers, and a 60-second drain; it returned 14,901 HTTP 200 and 300 HTTP 201 responses, zero HTTP 5xx, and one `RemoteProtocolError` disconnect on a rider location POST (no HTTP response). The error was captured by the client; API logs showed no 5xx/traceback and that rider's subsequent pings/orders completed. The run recorded 26 expired offers, zero late successful accepts, zero duplicate/unauthorized assignments, zero capacity violations (during or after), and zero pending stream messages. Database READY-to-first-offer latency p50/p95/p99 was 510/4,547/5,296 ms; READY-to-accepted-assignment was 1,835/32,677/37,409 ms. HTTP-observed p95/p99 assignment latency was 32,987/37,393 ms. This indicates slow tail assignment and a transient local Docker transport disconnect under this workload; both remain performance/reliability follow-up work. Full output is in `work/phase4-dispatch-stress.json`.
- A previous Phase 3 local location benchmark measured p95 773 ms at 100 riders with one disconnected request, and p95 6,569 ms at 1,000 riders, with bursts up to 9.17 seconds. Keep that throughput/latency investigation as Phase 7 work; this Phase 4 local stress result also does not establish production capacity.
- Added `WALKTHROUGH.md` with dispatch concurrency, transactional outbox, Redis Streams recovery, key constraints, test guide, and expected reviewer talking points.
- Final combined Phase 1–4 run: `pytest tests/test_phase1_runtime.py tests/test_phase2_orders_payments.py tests/test_phase3_locations.py tests/test_phase4_dispatch.py -q` => **26 passed, 0 failed** against the live API, PostgreSQL, and Redis. `/health` returned `200 {"status":"ok"}`, `/docs` returned HTTP 200, Redis returned PONG, and Alembic reported `0003_phase4 (head)`.
- Final Phase 4 review: `git diff --check` passed and no `.env` secret was included. After Phase 4 approval, created local commit `7a1d22d feat: implement concurrency-safe dispatch, rider capacity enforcement and offer recovery`. No remote push or deployment was performed.

### Phase 5 execution status (approved; 2026-12-23)

- Inspected the existing `GET /api/orders/{id}/track`, Redis Pub/Sub publication from rider location/status changes, transactional outbox and the existing ETA helper. Preserved the route, `event: snapshot` initial frame, `event: update` live frames, and legacy payload `type` values.
- Added migration `0004_phase5` with nullable restaurant coordinates; existing restaurants remain unknown until coordinates are provided, while evaluation actors are initialized from the assessment's `near` point. Missing coordinates yield unavailable ETA instead of fabricated points.
- Added `app/eta.py` using Haversine distance, configurable 20 km/h average speed, 1.25 road-distance factor, 300-second pickup handling, and 60-second minimum. Before pickup it estimates rider-to-restaurant + pickup handling + restaurant-to-delivery; after pickup it estimates rider-to-delivery. It rounds up, returns zero for delivered orders, unavailable for cancelled/offline/missing-route cases, and does not claim traffic routing or multi-order route sequencing.
- SSE subscribes to Redis before loading the authoritative order/location snapshot, closes the PostgreSQL session before streaming, and uses `redis.asyncio` for nonblocking pub/sub reads. Events include common order/rider/location/ETA/freshness/server-time fields and canonical JSON `event_type`, while preserving the older framing and `type` values. Snapshot timestamps allow clients to ignore buffered status/location events older than the state in the snapshot. Each connection has a bounded 64-event queue, 15-second heartbeat, disconnect cleanup, slow-consumer `resync`, and graceful Redis-outage event/close. Reconnect starts a fresh request and snapshot; Pub/Sub replay/Last-Event-ID is not implemented.
- Status changes and assignments publish through transactional outbox events. Rider pings remain Redis-only for location persistence and publish to every active order assignment for that rider. Redis stale-location cleanup removes the location atomically and queues one offline event per active order; the first fresh ping publishes online, location, and ETA updates. Tracking streams close after terminal status.
- Added `tests/test_phase5_tracking.py`: **10 passed, 0 failed** with live FastAPI, PostgreSQL, Redis and actual streaming HTTP clients. It covers JWT/resource authorization, unassigned and assigned snapshots, assignment/location/status/ETA/delivery/cancellation, ETA formulas, rider offline/online transitions, two subscribers on one order, one rider on two orders with order-scoped events, heartbeat, disconnect cleanup, reconnect snapshot, Redis interruption/recovery, and publication across two API processes.
- Added `scripts/benchmark_tracking.py` and ran 100 and 300 simultaneous SSE subscribers for 20 seconds while sending rider GPS pings every 5 seconds. At 100: 100/100 connections, 4 pings, 400/400 expected location events and 400/400 ETA events, no disconnects, event latency p50/p95/p99 30/39/41 ms, API memory about 82 MiB, PostgreSQL connections 23 total (1 active), Redis subscriber count 100 then 0 after disconnect. At 300: 300/300 connections, 4 pings, 1,200/1,200 location and 1,200/1,200 ETA events, no disconnects, latency 66/88/96 ms, API memory 98.5 MiB before / 101.2 MiB during, PostgreSQL 23 (1 active), Redis subscribers 300 then 0. Full reports: `work/phase5-tracking-100.json` and `work/phase5-tracking-300.json`. These short local runs are not production capacity claims.
- The optional same-origin `GET /tracking-demo` page uses browser `fetch` streaming so it can send Authorization without placing JWTs in committed code or URL parameters.
- Phase 7 follow-ups from Phase 4 remain: READY-to-assignment p95 32.7 seconds, p99 37.4 seconds, 26 expired offers, a transient rider-location `RemoteProtocolError`, and increased location latency at 1,000 riders. The Phase 5 tracking benchmark is a separate realtime fan-out measurement and does not resolve those dispatch/location findings.
- Final combined Phase 1–5 integration run: **36 passed, 0 failed** against the live FastAPI application, PostgreSQL and Redis. This included the 10 Phase 5 streaming tests and all prior authentication, orders, payment, location and dispatch cases. The 10-order/multi-rider dispatch wait is bounded at 30 seconds to allow recovery load during the full suite; the test passed in the combined run.
- Final runtime checks after the suite: `/health` returned HTTP 200 with `{"status":"ok"}`, `/docs` returned HTTP 200, `/tracking-demo` returned HTTP 200 with `text/html; charset=utf-8`, Redis returned PONG, and Alembic reported `0004_phase5 (head)`. The focused Phase 5 suite also passed **10/10**; benchmark reports are saved under `work/phase5-tracking-{100,300}.json`.
- Final `git diff --check` passed. Reviewed changed/untracked implementation and documentation files; `.env` remains ignored, no credentials were added, and no remote push or deployment was performed. Phase 5 was complete before Phase 6 approval.

### Phase 6 execution status (approved; 2026-12-23)

- Implemented the grounded support agent under `app/ai/`: five allowlisted native function tools, per-tool actor/order authorization, strict order-bound tool arguments, bounded model rounds/timeouts, structured claim validation, and deterministic customer-facing text rendered from database/Redis facts. Provider errors, disabled AI, missing keys, malformed calls and ungrounded claims use a safe tool-backed fallback. `AI_ENABLED` remains false by default.
- Added evidence-based delay classification for payment, restaurant acceptance/preparation, dispatch attempts/expired offers, rider freshness, pickup and delivery; reasons include observed evidence/timestamps and do not infer traffic or weather. The existing admin delay route is unchanged.
- Updated the support endpoint without changing its request fields or existing response fields. Added UUID/length validation, provider environment settings, HTTPX dependency, `.env.example` entries, the seven-scenario local demo, and support design/operations documentation.
- Verification: `tests/test_phase6_support.py` passed **14/14** against live FastAPI, PostgreSQL and Redis. Coverage includes real authenticated HTTP requests, tool reads against the real database and Redis, lifecycle and stale-location facts, native tool-call orchestration, unauthorized/unknown tools, ungrounded claims, bounded calls, provider error/fallback behavior, and evidence-based classifications.
- The first complete Phase 6 run exposed a dispatch integration test collision with riders left by earlier runs. The scenario now uses a unique randomized coordinate cell.
- Regression verification: Phase 1–5 integration suites passed **36/36** against the host FastAPI app and live PostgreSQL/Redis, and Phase 6 support integration tests passed **14/14** in a runner on the Compose network. The suites are separate because Phase 5 deliberately restarts Redis and resets temporary host port mappings.
- Ran `scripts/demo_support.py --output work/phase6-support-demo.json` successfully. All seven live scenarios completed: unpaid, accepted, READY/unassigned, assigned with fresh GPS, picked up, rider offline after stale cleanup, and delivered. The report is sanitized and shows `live_llm_enabled: false`; answers used the live-data deterministic fallback.
- Final runtime checks after integration runs: `/health` and `/docs` returned HTTP 200, authenticated `POST /api/support/ask` returned HTTP 200 with grounded facts, Redis `PING` returned `PONG`, and Alembic reported `0004_phase5 (head)`. `git diff --check` passed.

## Known scope limits

### Gemini live-provider verification

- Verified the configured Gemini API key can list models via the Gemini OpenAI-compatible models endpoint (HTTP 200). Both `gemini-helium` and `gemini-3.5-flash-lite` were available. Google's OpenAI compatibility documentation supports native Chat Completions tools and `tool_choice`; the model card identifies function calling support and low latency for Flash-Lite.
- `gemini-helium` returned a native `get_order_status` tool call in 44.9 seconds, but support calls exceeded the configured 60-second timeout. Selected the accessible `gemini-3.5-flash-lite`; a direct native tool call with an `order_id` argument completed in 2,228 ms.
- Restarted the API with `AI_ENABLED=true`, the OpenAI-compatible Gemini base URL, `AI_MODEL=gemini-3.5-flash-lite`, and 30-second timeout. The actual authenticated support request returned HTTP 200, `response_source=llm_tool_call`, `model_tools_called=[get_order_status]`, a server-executed authorized `get_order_status` call for the requested order, and grounded answer “Your order has been placed.” Facts reported `status=PLACED`, `payment_status=PENDING`, no rider assignment/location, and no ETA. Final observed endpoint latency: **5,446.3 ms**. Sanitized request evidence is in `work/gemini-live-verification.json`.
- Tested provider unavailability using a temporary API instance pointing to a closed local port. The real endpoint returned HTTP 200, `response_source=deterministic_fallback`, `fallback_reason=provider_unavailable_or_malformed`, grounded order/payment facts, and no model tool call in **171.4 ms**. Evidence is in `work/gemini-fallback-verification.json`.
- Post-change regressions: **36/36** Phase 1–5 and **14/14** Phase 6 passed. API `/health` and `/docs` returned HTTP 200; Redis returned PONG; Alembic was at `0004_phase5 (head)`. `.env` remains ignored and the key was not written to logs, reports, or tracked files. Phase 6 was approved and committed locally as `7d39534`; no push or deployment was performed.

Dispatch uses Redis Streams rather than Celery. Railway deployment remains unverified. See `EVALUATOR_AUDIT.md` for contract differences and `PERFORMANCE.md` for Phase 7 limits.

## Phase 7: performance, reliability and evaluator readiness

- Started from approved commit `7d39534`. Replaced the all-rider lock with a single eligible rider lock and a capacity recheck, bounded DB-backed request admission and connection pools, and enforced the 30-second offer lifetime.
- Added configurable real HTTP simulator, isolated Compose integration runner, evaluator contract checks, portable Docker command lookup, live Gemini verification and a Git history secret audit.
- Corrected the initial migration to use a frozen schema after a clean database exposed duplicate-column failures. Added liveness/readiness endpoints, API health checks, Redis timeouts and Docker build exclusions for local secrets.
- The isolated full regression and concurrency suite passed **53 tests, 0 failed**. It ran against a fresh PostgreSQL/Redis Compose project and included the new idempotency replay and evaluator contract tests. The runner removed only its own containers and volumes afterward.
- The final 300-order/100-rider/120-second workload delivered **300/300**, with zero recorded duplicate assignments, capacity violations, unauthorized assignments, successful expired accepts, expired offers, HTTP exceptions or 5xx responses. READY-to-assignment p50/p95/p99 was **2,588/4,182/5,320 ms**; GPS p95 was **1,250 ms** at **20.0 pings/s**. The default 200-order scenario delivered **200/200** with zero recorded violations or HTTP failures.
- Live Gemini selected the expected ETA, rider location and delay tools, with grounded `llm_tool_call` responses. The Git history audit found the configured webhook value in four historical blobs; no key or current webhook value appears in the current tracked tree. Coordinate rotation and history cleanup before publication. No history was rewritten, and nothing was pushed or deployed.
- Matched workload measurements and deployment limits are recorded in `PERFORMANCE.md` and `EVALUATOR_AUDIT.md`. Stop here for approval before any later work.


## Phase 8 security, deployment and bonuses

- Preserved the eight-commit development sequence while removing the evaluator webhook value and local database credentials from publication history. The original history was backed up privately outside the repository. Commit IDs changed during the authorized rewrite.
- Added Celery dispatch with Redis, a separate maintenance process, request correlation, production secret validation, bounded pools, health checks, graceful process shutdown and Railway release instructions.
- Added Redis atomic fixed-window limits and opt-in surge-aware radius expansion. Route-aware batching is deferred pending a validated route sequence and detour-aware ETA design.
- Verified isolated worker recovery, duplicate dispatch tasks, concurrent acceptance, rate-limit reset, live Gemini tools and provider failure fallback. See [PERFORMANCE.md](PERFORMANCE.md) for runtime results and [RAILWAY_DEPLOYMENT.md](RAILWAY_DEPLOYMENT.md) for deployment limits.
- Final isolated regression: 54 passed, 0 failed. Clean workloads delivered 200/200 and 300/300 orders with zero recorded invariant violations or HTTP failures. The final logging-enabled image passed the same 54 tests. A live logging smoke test verified request, order and dispatch job IDs.
- No push or deployment was performed. The private backup and production secrets remain outside the repository.

## Azure deployment verification — December 24, 2026

The Korea Central student VM runs the API, dispatch worker, maintenance, PostgreSQL and Redis with restart policies and persistent volumes. The spending limit is on. A subscription budget has actual-cost alerts at USD 50, 65, 75 and 80. Public HTTPS smoke verification passed 25 checks, and native Gemini tool calls and provider fallback were verified. The East Asia VM and its test resources were removed after regional Gemini verification. Deployment instructions and cost assumptions are in [AZURE_DEPLOYMENT.md](AZURE_DEPLOYMENT.md).

Public HTTPS verification also passed the native Gemini ETA, location and delay tool checks, admin authorization and rate-limit reset. The 200- and 300-order workloads delivered all orders in the isolated successful runs. Connection retries and the overlapping-run dispatch spike remain documented in [PERFORMANCE.md](PERFORMANCE.md).

The final isolated local regression run passed 56 tests with zero failures, including the two new simulator connection-retry tests. All five deployed containers use the `unless-stopped` restart policy, and the database volumes remain persistent.
