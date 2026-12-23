# Tomato Live dispatch walkthrough

This guide explains the Phase 4 dispatch path and how to demonstrate its concurrency guarantees. The API and workers are running in local Docker Compose; the database and Redis are real services in the integration tests.

## The dispatch path

```mermaid
sequenceDiagram
    participant Restaurant
    participant API
    participant PG as PostgreSQL
    participant Relay as Outbox relay / worker
    participant Redis as Redis Streams + GEO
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

1. Show `order_assignments` and the partial unique index in PostgreSQL, then explain why the database row lock is necessary even with Redis Streams.
2. Start two worker containers and create one paid READY order. Explain how transactional outbox publication avoids losing the dispatch event if the API exits after the READY transaction.
3. Show two simultaneous requests accepting the same offer. Both receive the same successful response, while PostgreSQL contains one accepted offer and one assignment.
4. Fill a rider's capacity with two pending offers. A third order waits; after one active assignment is delivered and released, retrying dispatch can use that free slot.
5. Stop a worker after its database commit but before acknowledgement. Show the pending Redis message being reclaimed and the existing offer preventing duplicate assignment.
6. Explain `409` for a late offer and how PostgreSQL time is checked after locks are acquired.

## Observed limits

The Phase 3 location benchmark is intentionally retained as a follow-up signal: the 1,000-rider run had p95 request latency of 6,569 ms and bursts as long as 9.17 seconds; the 100-rider run had one disconnected request. Profile the API/Redis path and use batching or separate API capacity in the planned Phase 7 performance work. A local Compose result does not predict cloud behavior.
