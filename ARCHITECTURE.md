# Architecture

```mermaid
flowchart LR
  Client[Customer / Restaurant / Rider] --> API[FastAPI API]
  API --> DB[(PostgreSQL)]
  API --> GEO[(Redis GEO)]
  API --> Q[Redis Streams dispatch queue]
  API --> Pub[Redis Pub/Sub tracking]
  Worker[Dispatch worker] --> Q
  Worker --> DB
  Worker --> GEO
  Browser[Customer SSE connection] --> API
  API --> Pub
```

## Ownership and data model

- `actors`: UUID identity, role and rider capacity. The token contains actor ID and role; each request also resolves the actor row.
- `orders`: customer, restaurant, total, delivery point, status, payment flag, optional assigned rider and dispatch state. Status changes are validated in the API against a fixed transition map.
- `idempotency_keys`: one request hash and resulting order per key. Reusing a key for a different actor or body returns `409`.
- `rider_locations`: one current location row per rider, updated in place. Redis GEO mirrors the latest point for radius search; old pings do not accumulate as rows.
- `offers`: one row per order/rider attempt with state and expiry. A `(order_id, rider_id)` uniqueness constraint prevents duplicate attempts.
- `payment_events`: provider event ID primary key, making webhook effects idempotent.
- `order_events`: durable order lifecycle/dispatch facts for audit and future replay tooling.

## Dispatch and race safety

The HTTP status handler commits `READY` and then enqueues an order ID; it never searches for a rider inline. The worker consumes a Redis Stream consumer group and takes a PostgreSQL row lock on the order before checking or creating an offer. A pending offer prevents a second offer for that order. It looks up nearby IDs with Redis GEO, removes riders whose database ping is at least 60 seconds old, then locks each rider row before measuring active assignments plus pending offers against capacity. Offer creation is committed before the worker acknowledges its queue item.

Acceptance locks rows in the same `order -> offer -> rider` order used by dispatch. The rider lock serializes accepts for different orders by the same rider; the order lock serializes competing accepts and dispatch attempts for one order. The offer must still be pending and unexpired, and capacity is rechecked while locked. The winning rider ID is stored on the order in the same transaction as marking the offer accepted. A late accept gets `409` and cannot assign the order. Expired riders are excluded from future attempts, and the worker offers to the next nearest eligible rider.

Redis Streams provides at-least-once queue delivery. Processing is idempotent because PostgreSQL is authoritative and the locked order/pending offer state makes repeated messages safe. The worker also scans a bounded set of READY orders with due retry times, repairing the commit-to-enqueue crash window and retrying when an eligible rider comes online. Redis Pub/Sub is intentionally ephemeral: SSE clients receive a database-backed snapshot when they connect, then live updates; reconnecting clients always refresh from the authoritative order endpoint.

## Tracking and ETA

Each rider ping replaces a single location row and Redis GEO member. Redis is used for nearest-neighbor candidate lookup; Postgres `updated_at` enforces offline expiry and provides an audit-quality latest timestamp. Tracking fan-out includes the rider point and a simple straight-line distance / 21 km/h estimate, rounded to minutes. It is a sensible baseline and not a road-network navigation estimate. Production routing can replace that function with a maps provider behind the same response shape.

## Trade-offs and next steps

- PostgreSQL row locks and constraints are the source of truth for assignment; Redis is never trusted to enforce rider capacity. This supports multiple API and worker processes.
- A single latest-location row limits write amplification and storage for 5-second pings. Redis GEO has one member per rider; stale members are filtered using PostgreSQL time and can be pruned by a maintenance job.
- Redis Pub/Sub prioritizes low-latency tracking; missed events are repaired on reconnect by the snapshot. A durable event broker can replace Pub/Sub if clients need guaranteed replay.
- Payments are a mock signed webhook, not a real payment provider. Production requires provider credentials and reconciliation.
- The customer support tools use deterministic rules to keep status factual. A model can later phrase tool results, but it must not set or infer order state.
- Batching and surge pricing are deliberately omitted so assignment/capacity invariants stay clear for the challenge walkthrough.

