# Architecture

```mermaid
flowchart LR
  Client[Customer / Restaurant / Rider] --> API[FastAPI API]
  API --> DB[(PostgreSQL)]
  API --> GEO[(Redis GEO)]
  API --> Outbox[(Transactional outbox)]
  Worker[Dispatch worker] --> Outbox
  Worker --> Q[Redis Streams dispatch queue]
  API --> Pub[Redis Pub/Sub tracking]
  Worker --> DB
  Worker --> GEO
  Browser[Customer SSE connection] --> API
  API --> Pub
```

## Ownership and data model

- `actors`: UUID identity, role and rider capacity. The token contains actor ID and role; each request also resolves the actor row.
- `orders`: customer, restaurant, total, delivery point, status, payment flag, optional assigned rider and dispatch state. Status changes are validated in the API against a fixed transition map.
- `idempotency_keys`: request hash and resulting order, with `(customer_id, key)` as the primary key. Identical requests by one customer return the original order; changed payloads for that customer/key return `409`. A different customer has a separate key scope.
- `rider_locations`: retained as a legacy/snapshot table for migrations and future periodic snapshots. The live location endpoint does not write this table per ping; no periodic PostgreSQL snapshot job is currently enabled.
- `offers`: one row per order/rider attempt with state and expiry. A `(order_id, rider_id)` uniqueness constraint prevents duplicate attempts.
- `payment_events`: provider event ID primary key plus canonical payload hash. Exact replays are acknowledged; changed content under the same ID returns `409`.
- `order_events`: durable order lifecycle facts with timestamp and optional actor ID.
- `outbox_events`: committed domain events waiting to be relayed to Redis Streams.

## Dispatch and race safety

The HTTP status handler commits `READY` and a `dispatch.ready` outbox row in the same PostgreSQL transaction; it never queues or searches for a rider inline. The worker locks unpublished outbox rows with `FOR UPDATE SKIP LOCKED`, writes them to Redis Streams, marks them published, and commits. A crash after stream publish but before the database commit can duplicate a message, so stream processing remains at-least-once and idempotent. The worker consumes a Redis Stream consumer group and takes a PostgreSQL row lock on the order before checking or creating an offer. A pending offer prevents a second offer for that order. It searches nearest-first with Redis GEO and filters last-seen scores against the 60-second online window. It then locks the nearby online rider rows in one ordered query and reads active assignment and pending-offer counts in grouped queries, skipping locked, stale, missing, and full-capacity riders. The candidate batch is bounded by `DISPATCH_CANDIDATE_LIMIT` (default 1,000). Offer creation is committed before the worker acknowledges its queue item. The worker also scans READY orders with due retry times, repairing retries when no rider is available.

Acceptance locks rows in the same `order -> offer -> rider` order used by dispatch. The rider lock serializes accepts for different orders by the same rider; the order lock serializes competing accepts and dispatch attempts for one order. The offer must still be pending and unexpired, and capacity is rechecked while locked. The winning rider ID is stored on the order in the same transaction as marking the offer accepted. A late accept gets `409` and cannot assign the order. Expired riders are excluded from future attempts, and the worker offers to the next nearest eligible rider.

Redis Streams is the dispatch broker; it is retained instead of Celery because the consumer group provides acknowledgements, pending-message reclamation, retry handling, and crash recovery for this single worker process group. PostgreSQL outbox rows close the READY-commit-to-publish crash window. Redis Pub/Sub is intentionally ephemeral: SSE clients receive an order snapshot from PostgreSQL plus a fresh rider-location snapshot from Redis when they connect, then live updates; reconnecting clients always refresh from the authoritative order endpoint.

## Rider location and online state

Redis is the source of truth for the current rider point and freshness. A location ping runs one Lua script that updates `tomato:riders:geo`, the rider metadata hash (`tomato:rider:{id}:location`), and `tomato:riders:last_seen` atomically. The script timestamps the update using Redis server time, so simultaneous requests are applied in Redis execution order. The public request schema has no client timestamp; clients therefore cannot submit out-of-order timestamps. Adding client-time ordering requires a versioned contract change.

The API does not write PostgreSQL on each ping. `LOCATION_OFFLINE_SECONDS` defaults to 60 seconds. Dispatch checks the last-seen score during candidate filtering, and offer acceptance rechecks the current location timestamp while holding database locks. This keeps stale riders ineligible even before cleanup runs. The worker periodically removes stale last-seen, GEO, and metadata entries with a Lua script that rechecks the score atomically; a concurrent fresh ping is either removed before it is applied or preserved after its score advances. Going offline does not clear assignments or change order ownership. Location Pub/Sub events are published only to order channels for orders assigned to that rider.

The Redis outage path fails location ingestion with HTTP 503 and a consistent error envelope; it never falls back to writing every ping to PostgreSQL. Since Redis is the live location store, Redis persistence and backup policy are operational requirements. A periodic durable snapshot is not implemented in this phase.

## Order, idempotency, and payment

Order creation validates the restaurant, delivery coordinates, and Decimal amount, then inserts the order, customer-scoped idempotency row, and creation history in one transaction. The composite key `(customer_id, key)` serializes concurrent duplicates through PostgreSQL uniqueness; on an insert race the losing transaction rolls back and returns the committed order only when its canonical request hash matches.

The lifecycle is `PLACED -> ACCEPTED -> READY -> PICKED_UP -> DELIVERED`; `CANCELLED` is allowed for a customer while `PLACED`, the owning restaurant while `ACCEPTED` or `READY`, or an admin. Both terminal statuses reject further transitions. Restaurant acceptance/readiness requires payment success, and only the assigned rider can pick up or deliver. Status changes lock the order row, record actor and timestamp in `order_events`, and commit state and side effects atomically.

Order reads are limited to the owning customer, owning restaurant, or assigned rider. Admin actors can read any order for operations.

The webhook verifies HMAC-SHA256 over the exact timestamp prefix and raw request bytes with constant-time comparison and a configurable timestamp tolerance. It locks the order, checks amount and state, then stores a unique event ID and canonical payload hash in the same transaction as the payment flag. Payment success leaves the order in `PLACED`; the restaurant must explicitly accept it. Replayed identical IDs return `{"received":true,"duplicate":true}`; reused IDs with different content are rejected with `409`. Historical payment events migrated without a fingerprint are marked with a sentinel and safely reject replay as a conflict because their original payload is unavailable.

## Tracking and ETA

Each rider ping replaces a single location row and Redis GEO member. Redis is used for nearest-neighbor candidate lookup; Postgres `updated_at` enforces offline expiry and provides an audit-quality latest timestamp. Tracking fan-out includes the rider point and a simple straight-line distance / 21 km/h estimate, rounded to minutes. It is a sensible baseline and not a road-network navigation estimate. Production routing can replace that function with a maps provider behind the same response shape.

## Trade-offs and next steps

- PostgreSQL row locks and constraints are the source of truth for assignment; Redis is never trusted to enforce rider capacity. This supports multiple API and worker processes.
- A single latest-location row limits write amplification and storage for 5-second pings. Redis GEO has one member per rider; stale members are filtered using PostgreSQL time and can be pruned by a maintenance job.
- Redis Pub/Sub prioritizes low-latency tracking; missed events are repaired on reconnect by the snapshot. A durable event broker can replace Pub/Sub if clients need guaranteed replay.
- Payments are a mock signed webhook, not a real payment provider. Production requires provider credentials and reconciliation.
- The customer support tools use deterministic rules to keep status factual. A model can later phrase tool results, but it must not set or infer order state.
- Batching and surge pricing are deliberately omitted so assignment/capacity invariants stay clear for the challenge walkthrough.

