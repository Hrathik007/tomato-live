# Tomato Live dispatch walkthrough

This guide explains the Phase 4 dispatch path and how to demonstrate its concurrency guarantees. The API and workers are running in local Docker Compose; the database and Redis are real services in the integration tests.

## The dispatch path

```mermaid
sequenceDiagram
    participant Restaurant
    participant API
    participant PG as PostgreSQL
    participant Relay as Outbox relay / worker
    participant Redis as Redis broker + GEO
    participant Rider
    Restaurant->>API: Change order to READY
    API->>PG: Lock order; commit READY + dispatch.ready outbox row
    Relay->>PG: Claim unpublished outbox rows (SKIP LOCKED)
    Relay->>Redis: XADD dispatch event; mark outbox published
    Relay->>PG: Lock order, then eligible rider rows
    Relay->>Redis: GEOSEARCH nearest online riders
    Relay->>PG: Check capacity; create 30-second pending offer
    Rider->>API: List offers and accept
    API->>PG: Lock order -> offer -> rider; check expiry/capacity
    API->>PG: Accept offer + assign order + insert assignment + tracking outbox
    Note over API,PG: One transaction; duplicate accepts return the same success
```

The database owns assignment and capacity truth. Redis provides location lookup and asynchronous delivery; it does not decide whether a rider has capacity.

## Concurrency invariants

1. **At most one pending offer per order.** The worker locks the READY order, checks existing pending offers, and the database partial unique index rejects a second pending row even if workers race.
2. **At most one active assignment per order.** The assignment table has a partial unique index on `order_id WHERE released_at IS NULL`.
3. **Capacity includes reservations.** A rider's load is active assignments plus unexpired pending offers. Creating an offer reserves a slot; accepting it changes reservation type in one transaction. Delivery/cancellation releases the active assignment once.
4. **Lock order stays consistent.** Acceptance acquires `order -> offer -> rider`; the order lock arbitrates competing riders, and the rider lock serializes different orders for the same rider. Worker rider selection uses sorted rider IDs and `SKIP LOCKED` to reduce contention.
5. **Expiry uses the database clock.** After acquiring the order lock, the handler obtains `clock_timestamp()` and checks `expires_at`. It cannot accept based on a timestamp captured before waiting for a lock.
6. **Outbox publication is at least once.** Domain state and outbox rows commit together. The relay publishes before setting `published_at`; a crash may repeat delivery, and consumers use durable order/offer state to make the repeat safe. Redis being unavailable leaves the row pending.
7. **Retries remain bounded.** Orders without a candidate use exponential delays with a configured cap. Stream messages are reclaimed after worker loss and poison entries are moved to a dead-letter stream after a bounded number of attempts.

## Where to inspect the implementation

- `app/dispatch.py`: nearest-first rider selection, pending reservation and retry scheduling.
- `app/main.py`: offer listing/acceptance, role checks, database lock order, lifecycle release.
- `app/worker.py`: outbox relay, consumer group, due-order retries, XAUTOCLAIM and dead-letter handling.
- `app/models.py`: offer/assignment state constraints and partial uniqueness.
- `migrations/versions/0003_phase4_dispatch_safety.py`: safe schema/data transition from previous offer-state strings and order assignments.
- `tests/test_phase4_dispatch.py`: live multi-request and worker-restart scenarios.
- `scripts/stress_dispatch.py`: assessment-scale HTTP workload and metrics collection.

## Run the checks

Start PostgreSQL, Redis, API, and two dispatch workers:

```sh
docker compose up -d --build --scale dispatch-worker=2
docker compose ps
curl -i http://localhost:8000/health
```

Run the focused concurrency suite (14 tests):

```sh
source .venv/bin/activate
pytest tests/test_phase4_dispatch.py -v
```

Run all runtime integration suites from Phases 1–4:

```sh
pytest tests/test_phase1_runtime.py tests/test_phase2_orders_payments.py \
  tests/test_phase3_locations.py tests/test_phase4_dispatch.py -v
```

Run the default 100-rider, 300-order, two-minute stress workload after enabling the evaluation actor hook in `.env`:

```sh
PYTHONPATH=. .venv/bin/python scripts/stress_dispatch.py \
  --orders 300 --duration-seconds 120 --drain-seconds 60 \
  --output work/phase4-dispatch-stress.json
```

The report records HTTP status/failure counts, end-to-end dispatch percentiles, assignment and delivery counts, rider-capacity violations sampled during the run and after it, expired offers, duplicate assignments, queue pending count, and run parameters. It describes only this local MacBook/Docker configuration; it is not a production sizing claim.

## A reviewer demo

1. Show `order_assignments` and the partial unique index in PostgreSQL, then explain why the database row lock is necessary even with a message broker.
2. Start two worker containers and create one paid READY order. Explain how transactional outbox publication avoids losing the dispatch event if the API exits after the READY transaction.
3. Show two simultaneous requests accepting the same offer. Both receive the same successful response, while PostgreSQL contains one accepted offer and one assignment.
4. Fill a rider's capacity with two pending offers. A third order waits; after one active assignment is delivered and released, retrying dispatch can use that free slot.
5. Stop a worker after its database commit but before acknowledgement. Show the pending Redis message being reclaimed and the existing offer preventing duplicate assignment.
6. Explain `409` for a late offer and how PostgreSQL time is checked after locks are acquired.

## Observed limits

The Phase 3 location benchmark is intentionally retained as a follow-up signal: the 1,000-rider run had p95 request latency of 6,569 ms and bursts as long as 9.17 seconds; the 100-rider run had one disconnected request. Profile the API/Redis path and use batching or separate API capacity in the planned Phase 7 performance work. A local Compose result does not predict cloud behavior.

## Phase 5 realtime tracking

### Example live frame

The server keeps the existing SSE framing (`event: snapshot`, then `event: update`) and adds the canonical `event_type` field. A rider-location update looks like:

```json
{
  "type": "location",
  "event_type": "rider_location",
  "order_id": "ORDER_ID",
  "status": "READY",
  "rider_id": "RIDER_ID",
  "rider_online": true,
  "location": {"lat": 40.713, "lng": -74.006, "heading": 90},
  "rider_location": {"lat": 40.713, "lng": -74.006},
  "lat": 40.713,
  "lng": -74.006,
  "location_freshness": {
    "online": true,
    "stale": false,
    "age_seconds": 0.01,
    "updated_at": "2026-12-23T15:00:00+00:00"
  },
  "eta_seconds": 420,
  "eta_minutes": 7,
  "server_timestamp": "2026-12-23T15:00:00+00:00"
}
```

An unavailable point or ETA is represented by `null`; stale coordinates are not included as live coordinates. Delivered orders have ETA 0. A cancelled order has unavailable ETA.

### Authenticated curl example

```sh
curl -N http://localhost:8000/api/orders/ORDER_ID/track \
  -H 'Accept: text/event-stream' \
  -H 'Authorization: Bearer CUSTOMER_JWT'
```

The JWT is checked before Redis subscription. The resource check permits the customer who owns the order, its restaurant, its assigned rider, or an admin, matching the existing order-read policy. A different customer receives 404; rider coordinates are published only on channels for that rider's active order assignments.

### Reviewer answers

- **Why SSE instead of WebSockets?** Tracking is server-to-client after an ordinary authenticated HTTP request. SSE provides a simple one-way stream, standard HTTP proxy headers, and reconnect behavior without adding a second protocol. Riders continue sending GPS through the existing HTTP location endpoint.
- **How does a location update reach a customer?** The API atomically updates Redis GEO, metadata, and last-seen state. It queries the rider's active order assignments and publishes an order-scoped `rider_location` and `eta_update` event to each order's Redis Pub/Sub channel. Every API instance subscribes to the same Redis service, so a ping handled by one instance reaches a customer connected to another.
- **How is ETA calculated?** `app/eta.py` calculates Haversine distances and applies a configurable 1.25 road-distance factor and 20 km/h average speed. Before pickup it adds rider-to-restaurant, 300 seconds of pickup time, and restaurant-to-customer. After pickup it estimates rider-to-customer. The result is rounded up and bounded by a 60-second minimum. It is not traffic-aware. The service has no delivery sequence model, so it estimates each order's direct legs.
- **What happens when the customer disconnects?** The response task is cancelled, its Pub/Sub reader is cancelled, and the subscription/Redis connection are closed. No PostgreSQL session remains open during the stream. On reconnect, the customer receives a fresh snapshot.
- **What happens when Redis becomes unavailable?** If unavailable before stream setup, the route returns 503. During a stream, it emits `tracking_unavailable` and closes. A browser or client reconnect gets a new snapshot after Redis recovers. Pub/Sub is not a durable event log; missed events are not replayed.
- **How are unrelated riders protected?** Authentication and resource ownership are checked before subscribing. The customer subscribes to one order-specific channel. Location publication queries only active assignments for the rider and writes each update to that order's channel; no global rider-location channel is exposed.
- **How does it handle thousands of connections?** The stream uses `redis.asyncio`, a bounded 64-event queue, and short-lived setup DB access rather than a DB connection per open stream. Slow readers receive `resync` and reconnect for a current snapshot. The local benchmarks verified 100 and 300 simultaneous connections, not thousands. Higher scale requires deployment-level testing of API memory, Redis client/output-buffer limits, proxy timeouts, and multi-instance connection distribution.

### Tests and benchmark

Run realtime integration tests against the running Compose stack:

```sh
pytest tests/test_phase5_tracking.py -v
```

Reproduce the benchmarks at the two verified connection counts:

```sh
PYTHONPATH=. .venv/bin/python scripts/benchmark_tracking.py \
  --connections 100 --duration-seconds 20 --gps-interval-seconds 5 \
  --output work/phase5-tracking-100.json
PYTHONPATH=. .venv/bin/python scripts/benchmark_tracking.py \
  --connections 300 --duration-seconds 20 --gps-interval-seconds 5 \
  --output work/phase5-tracking-300.json
```

Both actual runs opened every requested stream, delivered all 4 location and 4 ETA events per connection, and had no failed streams, ping failures or unexpected disconnects. Event delivery p50/p95/p99 was 30/39/41 ms at 100 connections and 66/88/96 ms at 300. PostgreSQL connections stayed at 23 (1 active) during both; Redis subscriber count returned to zero after each run. API container memory was about 82 MiB at 100 and 101 MiB at 300 during the run. See the JSON reports for exact before/during/after readings. These short MacBook/Docker measurements are not production capacity estimates.

Open [`/tracking-demo`](http://localhost:8000/tracking-demo) for the minimal same-origin browser demo. It uses a password-style input for the JWT, stores it only in memory, and sends it in the Authorization header; no credential is embedded in the HTML.

## Phase 6 support walkthrough

Run the sanitized local scenarios against Docker Compose after enabling the evaluation actor hook:

```sh
PYTHONPATH=. .venv/bin/python scripts/demo_support.py \
  --output work/phase6-support-demo.json
```

The demo creates isolated actor/order data, asks support questions while the order is awaiting payment, accepted, READY without an available rider, assigned, picked up, offline, and delivered. It exercises the actual signed payment webhook, order transitions, dispatch, rider location and support HTTP endpoints. The report contains order state, sanitized tool facts, classification, response source, and answer; it omits bearer tokens and provider credentials. The offline case waits for the configured stale-location threshold and cleanup interval.

The live LLM provider is optional and disabled by default. With no configured API key, the expected response source is `deterministic_fallback`; the same live PostgreSQL/Redis tools still ground the answer. The fake-provider integration tests exercise native function selection and validation separately. Before a real provider request, configure `AI_ENABLED`, `AI_API_KEY`, and the chosen compatible endpoint in the ignored `.env` file. Never place the key in a report, curl history, or committed file.

The main walkthrough points are the actor/order reauthorization in `app/ai/tools.py`, the bounded native tool loop and claim checks in `app/ai/agent.py`, and the evidence/threshold logic in `app/ai/delay_classifier.py`. The server intentionally renders critical order text from validated facts rather than returning free-form model statements.

## Phase 7 verification walkthrough

1. Run `PYTHONPATH=. .venv/bin/python scripts/run_integration.py` for an isolated live database and Redis suite. It includes concurrent order creation, offer acceptance, capacity, expiry, worker recovery and SSE tests.
2. Run the simulator commands in the README. Compare `ready_to_first_offer_latency_ms` with `ready_to_accepted_assignment_latency_ms`; the second also includes rider polling and acceptance. The database metrics check assignments, expiry and capacity after the drain.
3. Open [PERFORMANCE.md](PERFORMANCE.md) for measured results and limitations. Explain why the dispatch worker locks one rider and rechecks capacity, and why the server bounds requests before opening database sessions.
4. With a locally configured Gemini key, run `PYTHONPATH=. .venv/bin/python scripts/verify_gemini.py`. It creates a real assigned order, asks ETA, location and delay questions, and checks `llm_tool_call` and the selected tool for each.
5. Run `PYTHONPATH=. .venv/bin/python scripts/audit_secrets.py` before publication. It scans reachable Git blobs without printing secret values. Resolve any findings before a push.


## Phase 8 review

1. Start the local stack with `docker compose up -d --build --wait --scale dispatch-worker=2`. Check `/live`, `/ready` and `/docs`.
2. Trace a READY transition through the PostgreSQL outbox, the maintenance relay, Celery and the locked offer creation transaction. Explain why duplicate tasks are safe and why the 30-second expiry uses database time.
3. Run `PYTHONPATH=. .venv/bin/python scripts/run_integration.py` for the isolated HTTP and PostgreSQL/Redis regression suite. Historical stream-specific tests use the legacy backend in that disposable project.
4. The separate Celery and rate-limit verification script requires an isolated Compose project configured as described in its module docstring. It stops and restarts that project's workers, sends duplicate tasks, and tests simultaneous acceptance.
5. Show the simulator reports and [PERFORMANCE.md](PERFORMANCE.md). Explain the difference between database timestamps and HTTP observation latency.
6. Show the live Gemini and fallback reports in `work/phase8-gemini.json` and `work/phase8-fallback.json`. The reports omit credentials.
7. Review the optional surge formula in [ARCHITECTURE.md](ARCHITECTURE.md). Route batching remains deferred because a route sequence and detour-aware ETA must be validated alongside the existing capacity locks.
8. Review [RAILWAY_DEPLOYMENT.md](RAILWAY_DEPLOYMENT.md), then run the secret audit against all publication refs and the working tree. Cloud deployment and GitHub publication require approval.

## Azure evaluator walkthrough

Open the [Swagger page](https://tomato-live-kr.tailf48153.ts.net/docs) or [tracking demo](https://tomato-live-kr.tailf48153.ts.net/tracking-demo). Create isolated test actors with `POST /api/eval/actors`, then use their bearer tokens for the order, restaurant and rider flow. The public HTTPS smoke test verified authorization, idempotency, signed payment replay, dispatch, acceptance, pickup, delivery and SSE location/ETA events. Run the verification script with the matching webhook signing value supplied privately. See [AZURE_DEPLOYMENT.md](AZURE_DEPLOYMENT.md) for commands.
