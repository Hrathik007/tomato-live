# Architecture

```mermaid
flowchart LR
  Client[Customer / Restaurant / Rider] --> API[FastAPI API]
  API --> DB[(PostgreSQL)]
  API --> GEO[(Redis GEO)]
  API --> Outbox[(Transactional outbox)]
  Maintenance[Maintenance] --> Outbox
  Maintenance --> Q
  Worker[Dispatch worker] --> Q[Redis Celery broker]
  API --> Pub[Redis Pub/Sub tracking]
  Worker --> DB
  Worker --> GEO
  Browser[Customer SSE connection] --> API
  API --> Pub
```

## Ownership and data model

- `actors`: UUID identity, role, rider capacity, and optional restaurant coordinates. The token contains actor ID and role; each request also resolves the actor row. Restaurant coordinates are nullable because this service has no restaurant registration API; the eval hook seeds them from its supplied `near` point.
- `orders`: customer, restaurant, total, delivery point, status, payment flag, optional assigned rider and dispatch state. Status changes are validated in the API against a fixed transition map.
- `idempotency_keys`: request hash and resulting order, with `(customer_id, key)` as the primary key. Identical requests by one customer return the original order; changed payloads for that customer/key return `409`. A different customer has a separate key scope.
- `rider_locations`: retained as a legacy/snapshot table for migrations and future periodic snapshots. The live location endpoint does not write this table per ping; no periodic PostgreSQL snapshot job is currently enabled.
- `offers`: one row per order/rider attempt with state, expiry, response timestamp, and resolution reason. Constraints allow one `PENDING` offer per order and prevent duplicate attempts for a rider/order pair.
- `order_assignments`: the authoritative capacity ledger. An active assignment has `released_at IS NULL`; a partial unique constraint allows at most one active assignment per order. A rider's capacity is `active assignments + unexpired pending offers`.
- `payment_events`: provider event ID primary key plus canonical payload hash. Exact replays are acknowledged; changed content under the same ID returns `409`.
- `order_events`: durable order lifecycle facts with timestamp and optional actor ID.
- `outbox_events`: committed domain events waiting to be relayed to the broker or tracking channel.

## Dispatch and race safety

The HTTP status handler commits READY and a dispatch outbox event in the same PostgreSQL transaction. A separate maintenance process locks unpublished outbox rows with `FOR UPDATE SKIP LOCKED`, publishes Celery tasks to Redis and tracking events to Redis Pub/Sub, then commits the published markers. A crash between publish and commit can duplicate a task. Dispatch locks the order and checks for an existing pending offer before creating one. A partial unique index enforces one pending offer per order.

Dispatch searches Redis GEO nearest-first and filters last-seen scores against the online window. It reads capacity in batches, locks the nearest eligible rider, and rechecks capacity under that lock. The candidate batch is bounded by `DISPATCH_CANDIDATE_LIMIT`. Celery uses late acknowledgments, worker-loss rejection and bounded retries. Maintenance expires offers and scans due READY orders using `FOR UPDATE SKIP LOCKED` to recover missed enqueue attempts.
Acceptance locks rows in the order `order -> offer -> rider`; dispatch locks `order -> rider`. The rider lock serializes accepts and offer creation for different orders targeting the same rider; the order lock serializes competing accepts and dispatch attempts for one order. Expiration is checked using the PostgreSQL clock after lock acquisition, so a request waiting behind another transaction cannot use a stale application timestamp. Capacity is rechecked while locked. Acceptance marks the offer accepted, assigns the order, and inserts `order_assignments` plus a tracking outbox event in one transaction. Repeating acceptance by the winning rider returns the original success; competing riders and late/expired offers receive `409`. Expired or stale riders are excluded from future attempts, and the worker offers the order to the next nearest eligible rider. Delivery and cancellation set `released_at` once; the partial unique index and order lock prevent duplicate active assignments.

Celery uses Redis as its broker. PostgreSQL outbox rows close the READY-commit-to-publish crash window. Redis Pub/Sub is ephemeral. SSE clients receive a PostgreSQL order snapshot and a fresh Redis location snapshot on connection, then live updates. Reconnecting clients refresh authoritative state. The legacy Streams implementation remains available for historical integration tests.

Request correlation middleware emits structured request IDs, route templates, status and duration without logging headers, bodies or query strings. A Redis Lua script atomically increments fixed-window request counters and sets their expiry. Authenticated limits use the JWT subject, while unauthenticated requests use the client IP. Redis failures fail closed with HTTP 503. Limits can be configured separately for GPS, support and evaluation.

Optional surge dispatch expands the search radius only when the base radius has no eligible rider. Demand is the number of unassigned READY orders within the expanded radius. Supply is the sum of available base-radius slots for fresh, untried riders. Expansion occurs when demand divided by max(1, supply) meets the configured threshold. The expanded search retains nearest-first selection and the same capacity locks. This feature defaults off. Route sequencing and detour-aware batching remain deferred.
## Rider location and online state

Redis is the source of truth for the current rider point and freshness. A location ping runs one Lua script that updates `tomato:riders:geo`, the rider metadata hash (`tomato:rider:{id}:location`), and `tomato:riders:last_seen` atomically. The script timestamps the update using Redis server time, so simultaneous requests are applied in Redis execution order. The public request schema has no client timestamp; clients therefore cannot submit out-of-order timestamps. Adding client-time ordering requires a versioned contract change.

The API does not write PostgreSQL on each ping. `LOCATION_OFFLINE_SECONDS` defaults to 60 seconds. Dispatch checks the last-seen score during candidate filtering, and offer acceptance rechecks the current location timestamp while holding database locks. This keeps stale riders ineligible even before cleanup runs. The worker periodically removes stale last-seen, GEO, and metadata entries with a Lua script that rechecks the score atomically; a concurrent fresh ping is either removed before it is applied or preserved after its score advances. Going offline does not clear assignments or change order ownership. Location Pub/Sub events are published only to order channels for orders assigned to that rider.

The Redis outage path fails location ingestion with HTTP 503 and a consistent error envelope; it never falls back to writing every ping to PostgreSQL. Since Redis is the live location store, Redis persistence and backup policy are operational requirements. A periodic durable snapshot is not implemented in this phase.

## Order, idempotency, and payment

Order creation validates the restaurant, delivery coordinates, and Decimal amount, then inserts the order, customer-scoped idempotency row, and creation history in one transaction. The composite key `(customer_id, key)` serializes concurrent duplicates through PostgreSQL uniqueness; on an insert race the losing transaction rolls back and returns the committed order only when its canonical request hash matches.

The lifecycle is `PLACED -> ACCEPTED -> READY -> PICKED_UP -> DELIVERED`; `CANCELLED` is allowed for a customer while `PLACED`, the owning restaurant while `ACCEPTED` or `READY`, or an admin. Both terminal statuses reject further transitions. Restaurant acceptance/readiness requires payment success, and only the assigned rider can pick up or deliver. Status changes lock the order row, record actor and timestamp in `order_events`, and commit state and side effects atomically.

Order reads are limited to the owning customer, owning restaurant, or assigned rider. Admin actors can read any order for operations.

The webhook verifies HMAC-SHA256 over the exact timestamp prefix and raw request bytes with constant-time comparison and a configurable timestamp tolerance. It locks the order, checks amount and state, then stores a unique event ID and canonical payload hash in the same transaction as the payment flag. Payment success leaves the order in `PLACED`; the restaurant must explicitly accept it. Replayed identical IDs return `{"received":true,"duplicate":true}`; reused IDs with different content are rejected with `409`. Historical payment events migrated without a fingerprint are marked with a sentinel and safely reject replay as a conflict because their original payload is unavailable.

## SSE tracking and event ordering

`GET /api/orders/{id}/track` authenticates with the existing Bearer JWT and checks order ownership before creating a Redis subscription. Customers see only their own order; restaurant, assigned rider, and admin access follow the existing resource authorization helper. Each connection subscribes to `tomato:track:{order_id}` on shared Redis, so publishers and subscribers can be on different API instances. The stream preserves the existing `event: snapshot` and `event: update` frames and legacy JSON `type` values; new clients use canonical JSON `event_type` values (`snapshot`, `order_status`, `rider_assigned`, `rider_location`, `rider_offline`, `rider_online`, `eta_update`, `heartbeat`).

The endpoint registers the Redis subscription and consumes its acknowledgement before reading PostgreSQL order state and the current Redis location. It then closes the database session before returning the streaming response. Events published during snapshot creation are buffered and sent after the snapshot; they can duplicate a fact already reflected in the snapshot, so event payloads include server timestamps, `status_updated_at`, and location freshness `updated_at`. Clients treat the snapshot as authoritative and ignore buffered status/location data older than the corresponding snapshot timestamp. Browser reconnects start a new request and receive a fresh snapshot; no event IDs or replay are claimed.

The SSE handler uses `redis.asyncio` rather than blocking the FastAPI event loop. A background reader places messages in a bounded queue (`SSE_EVENT_QUEUE_SIZE`, default 64). On overflow, it sends `resync` and closes so the client reconnects for a current snapshot. A configurable heartbeat (`SSE_HEARTBEAT_SECONDS`, default 15) includes current online/freshness and ETA state. Client cancellation cancels the reader task, unsubscribes, and closes its Redis connection. Redis unavailability before streaming returns 503; during a stream it emits `tracking_unavailable` and ends the connection.

The initial `snapshot` contains order state, restaurant and delivery coordinates, rider identity if assigned, fresh rider coordinates or `null`, freshness (`online`, `stale`, `age_seconds`, `updated_at`), ETA seconds/minutes, and server timestamp. Live frames carry the same common fields and retain compatibility values such as `type: location` while adding `event_type: rider_location`. Status changes are inserted into the transactional outbox in the same database transaction as the status. Assignment and offer events also use the outbox. Location events remain ephemeral and are published to every active order assignment for that rider; a rider with two active orders produces separately scoped events for both order channels. Offline cleanup atomically removes stale Redis location state and adds one offline outbox event per active assignment. The first fresh ping detects the offline-to-online transition, publishes `rider_online`, then location/ETA updates. Completed/cancelled orders stop tracking location, and their streams close after their terminal event.

## ETA assumptions

`app/eta.py` uses Haversine distances multiplied by `ETA_ROAD_DISTANCE_FACTOR` (default 1.25), then divides by `ETA_AVERAGE_SPEED_KMH` (20 km/h). Before pickup it adds rider-to-restaurant and restaurant-to-delivery legs plus `ETA_PICKUP_HANDLING_SECONDS` (300 seconds). After pickup it estimates rider-to-delivery only. The result is rounded up and bounded by `ETA_MINIMUM_SECONDS` (60). Missing restaurant coordinates or fresh rider coordinates yield unavailable ETA; delivery yields zero, cancellation yields unavailable. No traffic service exists. The system does not store delivery sequencing for multi-order riders, so ETA estimates the direct legs for that order and can understate waits behind another delivery.

The optional `GET /tracking-demo` page uses a same-origin `fetch` stream so the browser can send Authorization headers. It holds the supplied token in memory only and is not part of the API's authentication model.

## Grounded AI support and delay classification

`POST /api/support/ask` first authenticates the Bearer token and authorizes the order with the same resource policy as order reads. The handler closes its request database session before calling the provider. `app/ai/agent.py` uses the OpenAI-compatible Chat Completions endpoint with native function tools, a bounded timeout, and a bounded tool-call loop. The Gemini default is `gemini-3.5-flash-lite`; configure `AI_BASE_URL` and `AI_MODEL` to override it.

The model receives only the question, authorized order ID, and the selected backend tool results. It does not receive JWTs, customer names/contact details, delivery addresses, SQL, or direct database/Redis access. `app/ai/tools.py` allowlists five functions and validates strict JSON arguments. Every tool independently reloads the actor and order and verifies their relationship. The tool schema restricts `order_id` to the server-bound UUID; a mismatched or extra argument is rejected. Tools use short PostgreSQL sessions and read rider freshness from Redis and ETA from `app/eta.py`.

For the OpenAI provider, the model's final output must be structured JSON containing an allowed intent and claims that exactly match retrieved scalar facts. Gemini's compatible path stops after the native tool-selection turn and executes that relevant, allowlisted tool; it does not spend another slow model round-trip on wording. The API does not return free-form model prose: it renders critical customer text from validated intent and current tool results. The response preserves the prior `answer`, `order_id`, `status`, `eta_minutes`, and `grounded` fields and adds facts, classification, tool names, and `response_source` metadata. This deliberately trades stylistic variation for predictable status, ETA, and location statements. A response source of `llm_tool_call` means the model selected a relevant tool that was successfully executed; `deterministic_fallback` means local tools rendered the response because AI was disabled, unconfigured, unavailable, malformed, or rejected by validation.

```mermaid
sequenceDiagram
  participant C as Customer
  participant A as FastAPI support endpoint
  participant L as OpenAI-compatible model
  participant T as Authorized backend tools
  participant P as PostgreSQL
  participant R as Redis
  C->>A: JWT + order_id + question
  A->>P: Verify order ownership
  A->>A: Close request DB session
  A->>L: Question + bound order ID + tool schemas
  L-->>A: Native function call + strict arguments
  A->>T: Allowlisted tool with server-bound actor/order
  T->>P: Reauthorize and read order/timeline/assignments/offers
  T->>R: Read latest rider location when needed
  T-->>A: Sanitized structured facts
  opt Provider requires a claim-validation turn
    A->>L: Sanitized tool facts
    L-->>A: Allowed intent + fact claims
    A->>A: Validate claims against facts
  end
  A->>A: Render critical text from validated facts
  A-->>C: Grounded response + source metadata
```

`app/ai/delay_classifier.py` uses configurable elapsed-time thresholds and actual order, status-event, assignment, offer-expiry, and rider-location evidence. It distinguishes PAYMENT_PENDING, RESTAURANT_ACCEPTANCE_DELAY, RESTAURANT_PREPARATION_DELAY, NO_RIDER_AVAILABLE, OFFER_TIMEOUT, RIDER_OFFLINE, PICKUP_DELAY, DELIVERY_DELAY, ON_TRACK, and UNKNOWN. Each result includes evidence, relevant timestamps, and classification time. READY alone is not evidence of no riders; dispatch attempts and offer history are checked. No traffic/weather reason is produced without data. The existing admin `GET /api/admin/delays/classify` endpoint and response shape remain intact.

When provider use is unavailable, the same authorized data tools execute a deterministic fallback. Provider errors and malformed outputs are mapped to non-sensitive reason codes and are not logged with response bodies or API keys. `AI_ENABLED` defaults to false. The local Gemini verification used `gemini-3.5-flash-lite` through the OpenAI-compatible endpoint and is recorded with sanitized results in `work/gemini-live-verification.json`; a closed-port provider-failure check is recorded in `work/gemini-fallback-verification.json`. The API key stays in ignored `.env`, and provider errors are not logged with response bodies or credentials. `scripts/demo_support.py` creates local order scenarios and writes a sanitized JSON report without tokens.

## Trade-offs and next steps

- PostgreSQL row locks and constraints are the source of truth for assignment; Redis is never trusted to enforce rider capacity. This supports multiple API and worker processes.
- A single latest-location row limits write amplification and storage for 5-second pings. Redis GEO has one member per rider; stale members are filtered using PostgreSQL time and can be pruned by a maintenance job.
- Redis Pub/Sub prioritizes low-latency tracking; missed events are repaired on reconnect by the snapshot, not replayed from a durable log.
- Payments are a mock signed webhook, not a real payment provider. Production requires provider credentials and reconciliation.
- Customer support uses native function calls for tool selection and verified facts; the server renders critical text deterministically and falls back to the same tools when provider calls fail.
- Batching and surge pricing are deliberately omitted so assignment/capacity invariants stay clear for the challenge walkthrough.


## Phase 7 capacity and readiness

Dispatch reads nearby rider capacity in batches, locks only the nearest eligible rider with `FOR UPDATE SKIP LOCKED`, and checks capacity again after acquiring that lock. Acceptance locks the order, offer and rider, checks the database clock and current location, and commits the assignment and event together. The offer lifetime is constrained to exactly 30 seconds. Locks remain the authority; the initial batch read is only a candidate filter.

The API bounds concurrent DB-backed requests before they enter the sync thread pool. Support has a separate limit because provider calls can take seconds. SSE connections release their DB session before streaming. `/live` reports process liveness; `/ready` and `/health` check PostgreSQL and Redis. The API connection pool is bounded and Redis connections have timeouts. Redis uses AOF and a named volume in local Compose; PostgreSQL has its own named volume. Run migrations once before starting replicas in deployment.

The initial migration contains a frozen schema so a new database can advance through every revision. See [docs/reports/PERFORMANCE.md](docs/reports/PERFORMANCE.md) for measurement methodology and [docs/audits/EVALUATOR_AUDIT.md](docs/audits/EVALUATOR_AUDIT.md) for contract differences.

## Azure evaluator deployment

One Korea Central VM hosts the five Compose services. Tailscale Funnel proxies HTTPS to the loopback-bound API. PostgreSQL and Redis stay on the Compose network with persistent volumes. A controlled migration precedes application startup. The Celery worker and maintenance process remain separate. The deployment uses a single burstable VM and has a single failure domain. See [Azure deployment](docs/deployment/AZURE_DEPLOYMENT.md).
