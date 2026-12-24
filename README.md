# Tomato Live

Order dispatch and live delivery tracking API for a single-city food delivery service. The API and dispatch worker are separate processes from the same image. PostgreSQL owns durable order/assignment state; Redis handles rider GEO lookup, the Celery broker, rate limiting, and live fan-out. A separate maintenance process relays the transactional outbox and handles expiry.

## Run locally

Requirements: Python 3.12 and Docker Desktop with Compose. On Apple Silicon, Docker Desktop runs the Compose services in its Linux/arm64 VM.

```sh
cp -n .env.example .env
# Edit .env privately before starting. Set POSTGRES_PASSWORD and the matching
# password in DATABASE_URL, JWT_SECRET, and the evaluator WEBHOOK_SECRET.
docker compose up --build --wait
```

The API is at `http://localhost:8000`; interactive OpenAPI is at [`/docs`](http://localhost:8000/docs). The example enables the evaluator actor hook for local evaluation. Set `WEBHOOK_SECRET` to the exact assessment value for evaluation, and set a private `JWT_SECRET` before exposing a deployment. Local Compose runs migrations before API startup. Railway uses a controlled pre-deploy migration step. To stop: `docker compose down`; persisted local data stays in named volumes. Use `docker compose down -v` only when you intend to erase local data.

For local Python development, create `.venv` with Python 3.12, activate it, then run `python -m pip install -e '.[dev]'`. The Compose API and worker override database/Redis hostnames to `postgres` and `redis`; host-run Python needs reachable database and Redis URLs. The default Compose stack keeps those services private. The integration runner publishes temporary local ports for its own tests.

Run all real HTTP, PostgreSQL, Redis and concurrency tests in a disposable Compose project:

```sh
PYTHONPATH=. .venv/bin/python scripts/run_integration.py
```

The runner uses a unique project name and free local ports. It removes only its own test containers and volumes afterward. The suite deliberately interrupts Redis and workers, so do not run it against a shared stack.

### Test actors and login tokens

The challenge actor hook returns a JWT for each generated actor and is controlled by `ENABLE_EVAL_HOOKS` (set to `true` for evaluation; disabled by default in application configuration). Example:

```sh
curl -X POST http://localhost:8000/api/eval/actors \
  -H 'Content-Type: application/json' \
  -d '{"riders":2,"restaurants":1,"customers":1,"near":{"lat":12.9716,"lng":77.5946},"rider_capacity":2}'
```

Use the returned `token` as `Authorization: Bearer <token>`. There is no shared demo password. The eval hook is intended for an isolated challenge deployment; disable it for a public production launch. The exact evaluator routes are documented under `/docs`.

To provision the first admin after applying migrations, run `python -m app.bootstrap_admin` inside the API container and store the printed JWT securely. The challenge actor hook intentionally does not mint admin identities.

### Payment webhook example

The signature is HMAC-SHA256 over `<unix-seconds>.<raw-body>`, using `WEBHOOK_SECRET`. This local example signs the exact bytes sent:

```sh
set -a; . ./.env; set +a
body='{"id":"pay_evt_1","type":"payment.succeeded","data":{"order_id":"ORDER_ID","amount":499}}'
t=$(date +%s)
sig=$(printf '%s.%s' "$t" "$body" | openssl dgst -sha256 -hmac "$WEBHOOK_SECRET" | awk '{print $NF}')
curl -X POST http://localhost:8000/api/payments/webhook \
  -H "X-Signature: t=$t,v1=$sig" -H 'Content-Type: application/json' --data-binary "$body"
```

The service rejects bad signatures, timestamps outside the configured tolerance (five minutes by default), mismatched amounts, and invalid state. A payment event ID and payload fingerprint are stored once; an identical duplicate is acknowledged, while a changed payload using that ID returns `409`. Payment success sets the payment flag but leaves the order `PLACED`; the restaurant must accept it through the status endpoint.

## API flow

1. A customer creates an order using `POST /api/orders` with `Idempotency-Key`. The order starts `PLACED` with pending payment.
2. A valid payment webhook marks payment successful but leaves the order `PLACED`. The restaurant explicitly changes it to `ACCEPTED` and then `READY` with `POST /api/orders/{id}/status`.
3. The READY transition and `dispatch.ready` outbox row commit together. Maintenance relays outbox rows to Celery on Redis, then dispatch workers select the nearest online rider with capacity and create a 30-second offer. The rider can inspect offers and accept one. On timeout, dispatch excludes that rider and offers the order to the next candidate.
4. Riders send `POST /api/riders/{id}/location` pings (typically every five seconds). The API atomically updates current location and freshness in Redis without writing PostgreSQL per ping. Customers subscribe with `GET /api/orders/{id}/track` using `Accept: text/event-stream` and a Bearer JWT. Events include an order snapshot, current rider coordinates and a straight-line ETA estimate.
5. The assigned rider advances the order through `PICKED_UP` and `DELIVERED`.

## Live tracking and ETA

Customers authenticate with their Bearer JWT and can subscribe only to orders they own. `GET /api/orders/{id}/track` is an SSE endpoint. It keeps the original `event: snapshot` first frame and `event: update` live frame; live JSON retains legacy `type` values and adds canonical `event_type` values such as `order_status`, `rider_assigned`, `rider_location`, `rider_offline`, `rider_online`, `eta_update`, and `heartbeat`.

```sh
curl -N http://localhost:8000/api/orders/ORDER_ID/track \
  -H 'Accept: text/event-stream' \
  -H 'Authorization: Bearer CUSTOMER_JWT'
```

The snapshot contains the order, restaurant and delivery coordinates, assigned rider ID, current fresh rider location or `null`, online/freshness fields, `eta_seconds`/`eta_minutes`, and a server timestamp. Coordinates use `lat`/`lng`. Live updates carry `order_id`, `status`, `rider_id`, location freshness, and ETA fields. Stale coordinates are never sent as a live point. A delivered order reports ETA 0; a cancelled order reports unavailable ETA.

ETA uses Haversine legs adjusted by `ETA_ROAD_DISTANCE_FACTOR` (1.25) and divided by `ETA_AVERAGE_SPEED_KMH` (20 km/h). Before pickup it estimates rider-to-restaurant + pickup handling (`ETA_PICKUP_HANDLING_SECONDS`, 300 seconds) + restaurant-to-customer; after pickup it estimates rider-to-customer. Estimates are rounded up and respect `ETA_MINIMUM_SECONDS` (60). Restaurant coordinates are nullable and evaluator actors are initialized at the supplied `near` point. If route coordinates or a fresh rider location are missing, ETA is `null`. This is not traffic-aware routing, and multi-order delivery sequencing is not modeled.

The API subscribes to Redis Pub/Sub before reading the snapshot, then sends the snapshot before buffered live events; clients should treat the snapshot as authoritative and compare the included status/location timestamps if a buffered event is older. Browser `EventSource` reconnects to the same URL and receives a new snapshot. Redis Pub/Sub does not replay missed events or implement `Last-Event-ID`. Each stream uses an async Redis connection, a bounded event queue (`SSE_EVENT_QUEUE_SIZE`, 64), and no PostgreSQL connection for the stream lifetime. A slow consumer receives `resync` and the connection closes; a Redis outage before startup returns 503, while an outage during a stream emits `tracking_unavailable` and closes. Reconnection fetches current state again.

Each API instance subscribes to the same order-specific Redis channel, so a location ping handled by one instance reaches subscribers connected to another. The dispatch worker detects stale rider locations after 60 seconds and publishes one offline event per active order; a fresh ping emits online recovery, location, and ETA updates. Coordinates are sent only on channels belonging to that rider's active order assignments.

All error responses use `{"error":{"code":"...","message":"...","details":...}}`. `/health` checks PostgreSQL and Redis. Customer support uses backend tools to fetch current order facts and an optional OpenAI-compatible model to select relevant tools. The admin delay endpoint remains `/api/admin/delays/classify`.

## Grounded AI customer support

`POST /api/support/ask` keeps the request shape `{ "order_id": "UUID", "question": "..." }` and the existing `answer`, `order_id`, `status`, `eta_minutes`, and `grounded` response fields. The additive `facts`, `delay_classification`, `response_source`, `fallback_reason`, `tools_called`, and `model_tools_called` fields show evidence and whether the model or deterministic fallback handled the request.

```sh
curl -X POST http://localhost:8000/api/support/ask \
  -H 'Content-Type: application/json' \
  -H 'Authorization: Bearer CUSTOMER_JWT' \
  -d '{"order_id":"ORDER_UUID","question":"Where is my order and when will it arrive?"}'
```

The five allowlisted native function tools are `get_order_status`, `get_rider_location`, `get_order_eta`, `get_order_timeline`, and `classify_delay_reason`. Each receives only the order ID, which is constrained to the authorized ID in its JSON schema; each tool rechecks the actor and order relationship before opening its own short database session. Location and ETA tools read Redis and the existing ETA service. No arbitrary SQL or model-selected customer ID is accepted.

The model receives the question, the authorized order ID, and tool results needed to answer it. It never receives a JWT, customer contact information, or delivery address. OpenAI providers must return a JSON intent and exact claims matching tool output; Gemini's compatible path completes after its native tool selection and one authorized tool execution to avoid an expensive second model turn. In both cases, the API renders status, location, ETA, and delay facts from backend results instead of returning free-form model prose. This keeps critical values deterministic. If AI is disabled, the key is missing, a provider fails, a tool call is invalid or irrelevant, the loop limit is reached, or claims fail validation, the same authorized tools produce a deterministic answer with `response_source: "deterministic_fallback"` and a safe `fallback_reason`.

AI is disabled by default. For a live provider request, add these values to the ignored project `.env` file (never commit the key), then rebuild/restart the API:

```dotenv
AI_ENABLED=true
AI_PROVIDER=openai_compatible
AI_API_KEY=your-provider-api-key
AI_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai
AI_MODEL=gemini-3.5-flash-lite
AI_TIMEOUT_SECONDS=30
AI_MAX_TOOL_ROUNDS=4
```

For Gemini, keep `AI_PROVIDER=openai_compatible`, set `AI_BASE_URL` and `AI_MODEL` to the values shown, and put the key from Google AI Studio in `AI_API_KEY`. Google documents `tools` and `tool_choice` on its OpenAI-compatible endpoint. `gemini-3.5-flash-lite` is the selected model because it is available to the configured key, supports function calling, and is optimized for lower latency. The adapter omits `temperature` for Gemini; it uses `reasoning_effort=minimal` only with `gemini-helium`. Never paste the key into chat or commit `.env`. See [Gemini OpenAI compatibility, including function calling](https://ai.google.dev/gemini-api/docs/openai) and [Gemini 3.5 Flash-Lite model capabilities](https://ai.google.dev/gemini-api/docs/models/gemini-3.5-flash-lite).

Delay reasons are deterministic and require evidence plus elapsed thresholds: payment pending, restaurant acceptance/preparation, no rider available, expired offer, rider offline, pickup delay, delivery delay, on track, or unknown. The classifier includes the reason code, explanation, evidence, timestamps, and classification time. An unassigned READY order is not labeled as having no riders unless dispatch attempts and elapsed time support it. Traffic and weather are never inferred.

The seven-scenario live-data demo creates local challenge orders and writes a sanitized report without bearer tokens:

```sh
PYTHONPATH=. .venv/bin/python scripts/demo_support.py
```

The offline scenario waits for the configured stale-location timeout plus the worker cleanup interval. The script requires `ENABLE_EVAL_HOOKS=true`. Do not run it against production data.

## Simulator and evaluation workload

Run only against an isolated local evaluation stack with `ENABLE_EVAL_HOOKS=true` and the matching `WEBHOOK_SECRET` configured in `.env`:

```sh
PYTHONPATH=. .venv/bin/python scripts/simulator.py --output work/simulator-report.json
PYTHONPATH=. .venv/bin/python scripts/simulator.py --orders 300 --riders 100 \
  --restaurants 2 --customers 300 --duration-seconds 120 --drain-seconds 60 \
  --concurrency 40 --output work/phase7-stress.json
```

Defaults are 200 orders, 100 riders, two restaurants, 200 customers, a 60-second generation window and a 60-second drain. Set `--capacity`, `--poll-seconds`, and `--concurrency` to adjust the run. The simulator creates orders, signs payment events, accepts and readies orders, moves riders every five seconds, accepts offers, and marks pickup and delivery. It reports database-verified assignment invariants and HTTP/GPS measurements. The report requires Docker Compose access to the same stack for database checks. It creates persistent evaluation data; do not point it at production. Use a fresh stack or `--center-lat` and `--center-lng` in a different area for repeated runs, so riders from an earlier run cannot receive the new offers.

`/live` checks the API process; `/ready` and the existing `/health` check PostgreSQL and Redis. For live Gemini checks, configure the private key locally and run `PYTHONPATH=. .venv/bin/python scripts/verify_gemini.py`. See [EVALUATOR_AUDIT.md](EVALUATOR_AUDIT.md) for contract coverage and gaps.

## Feature status

- Implemented: JWT bearer auth and customer/restaurant/rider/admin role checks; request validation; legal order state transitions; customer-scoped, request-hash idempotency; signed, conflict-detecting payment event replay protection; transactional outbox to Celery/Redis and tracking Pub/Sub; atomic Redis GEO/current-location/last-seen updates; stale rider exclusion after 60 seconds; bounded nearest-first dispatch with batch capacity reads; 30-second expiring offers; database-backed capacity reservations and active assignments with PostgreSQL locking/uniqueness; bounded dispatch retries and maintenance recovery; SSE tracking with ETA; authorized AI function tools with deterministic delay classification and grounded fallback; OpenAPI docs.
- Deployment: Docker Compose provides PostgreSQL, Redis, API, and an independent dispatch worker. Alembic owns schema versioning.
- Simulator: `scripts/simulator.py` runs real HTTP lifecycle and moving GPS traffic and writes a sanitized metrics report. See the commands below and [PERFORMANCE.md](PERFORMANCE.md).
- Challenge hook: `POST /api/eval/actors` must be enabled with `ENABLE_EVAL_HOOKS=true` in the challenge deployment.

### Verification log

- Phase 1–5 regression suites: **36 passed, 0 failed** against the running HTTP, PostgreSQL, Redis and worker stack. Phase 6 support integration suite: **14 passed, 0 failed** in the Compose network.
- Phase 6 demo: `scripts/demo_support.py --output work/phase6-support-demo.json` completed all seven real HTTP scenarios (unpaid, accepted, ready/unassigned, assigned, picked up, offline, delivered).
- Gemini live check: `gemini-3.5-flash-lite` was available and made a native `get_order_status` tool call. Authenticated `POST /api/support/ask` returned HTTP 200 with `response_source=llm_tool_call`, grounded order facts and the answer “Your order has been placed.”; measured endpoint latency was 5,446.3 ms. Provider failure returned grounded `deterministic_fallback` in 171.4 ms. Sanitized evidence is in [`gemini-live-verification.json`](work/gemini-live-verification.json) and [`gemini-fallback-verification.json`](work/gemini-fallback-verification.json). The key remains only in ignored local `.env`.
- Final runtime checks: `/health` **200**, `/docs` **200**, Redis **PONG**, Alembic `0004_phase5 (head)`, and `git diff --check` passed. Phase 7, deployment and publication were not performed.
- `docker compose up --build` applies Alembic migrations before API startup; `/health` checks PostgreSQL and Redis, and `/docs` exposes OpenAPI.
- Phase 3 benchmark harness: `python scripts/benchmark_locations.py --duration-seconds 15 --interval-seconds 5 --concurrency 100 --output work/phase3-location-benchmark-final.json`. One local run sent 300 pings across 100 riders with 299 HTTP 200 responses and 1 disconnected request (p50 498 ms, p95 773 ms), and 3,000 pings across 1,000 riders with all HTTP 200 responses (p50 3,638 ms, p95 6,569 ms). Location-table PostgreSQL insert/update statistics were unchanged at 16; Redis memory was 2,266,608 bytes after the run. The 1,000-rider burst durations reached 9.17 seconds, so this local single-container result does not demonstrate sustained production capacity at the five-second target.
- Phase 4 stress run: 100 riders, 300 orders readied over 120 seconds, and 60 seconds to drain. All 300 orders were assigned and delivered; there were no capacity violations, duplicate assignments, late successful accepts, HTTP 5xx responses, or pending stream messages. The run did record 26 expired offers, long p95 assignment latency (about 33 seconds), and one rider-location request disconnected without an HTTP response. See [`work/phase4-dispatch-stress.json`](work/phase4-dispatch-stress.json) and the analysis in `IMPLEMENTATION_PLAN.md`; these local measurements do not establish production capacity.
- Phase 5: `pytest tests/test_phase5_tracking.py -q` passed **10/10** against real HTTP, PostgreSQL, and Redis. The reproducible 20-second/5-second GPS runs delivered all expected events to 100 and 300 simultaneous SSE subscribers. At 100, location event p50/p95/p99 was 30/39/41 ms; API container memory was about 82 MiB; PostgreSQL connections remained 23 (1 active); Redis subscribers returned from 100 to 0 after disconnect. At 300, latency was 66/88/96 ms; memory was 98.5 MiB before and 101.2 MiB during; PostgreSQL connections stayed 23 (1 active); Redis subscribers returned from 300 to 0. Neither run had failed SSE connections, unexpected disconnects, failed pings, or event loss. These short local benchmarks are not production capacity claims. Full measurements are in [`phase5-tracking-100.json`](work/phase5-tracking-100.json) and [`phase5-tracking-300.json`](work/phase5-tracking-300.json).

Open the optional same-origin browser demo at [`/tracking-demo`](http://localhost:8000/tracking-demo). It keeps the JWT in page memory and uses `fetch` streaming so it can send the Bearer header.

### Dispatch walkthrough

See [`WALKTHROUGH.md`](WALKTHROUGH.md) for the locking protocol, capacity invariant, retry and recovery behavior, race scenarios, and a review script for presenting the implementation.

## AI usage log

AI assistance was used to draft the service structure, API implementation, docs, and simulator. The support path is deterministic by default; an optional configured provider receives only the question, authorized order ID, and selected backend tool results, never a JWT or customer contact details. Critical order statements remain grounded in PostgreSQL/Redis facts. The challenge submission owner should review and understand every file before publishing.

## Phase 7 verification (historical)

The isolated full regression suite passed **53/53**. The final 300-order workload delivered **300/300** and the default scenario delivered **200/200**. See [PERFORMANCE.md](PERFORMANCE.md) for the workload methodology, measured results, limitations and Git history audit. The live Gemini checks are in [work/phase7-gemini.json](work/phase7-gemini.json). No deployment or push has been performed.

## Deployment notes

Deploy the `api` and `dispatch-worker` commands as separate long-running processes using the same image, with managed PostgreSQL and Redis. Set environment variables from `.env.example`; keep `JWT_SECRET` private and set `WEBHOOK_SECRET` to the exact value supplied in the assessment instructions for challenge verification. Run migrations once as a release step. Use HTTPS at the ingress, configure proxy buffering off for SSE, and scale API replicas independently. Keep the dispatch worker consumer group shared. Redis GEO and per-rider Redis metadata contain current GPS state; GPS pings do not write to PostgreSQL.

## Repository checklist

## Phase 8 deployment and verification

## Publication and evaluation status

- GitHub repository: [Hrathik007/tomato-live](https://github.com/Hrathik007/tomato-live). The sanitized local revision has not been published to that repository.
- Live API, Swagger and tracking demo URLs are pending deployment. No public deployment verification has been performed.
- Local verification passed 54 integration tests and delivered 200/200 and 300/300 simulator orders. See [PERFORMANCE.md](PERFORMANCE.md) for the measurements.
- Evaluators can obtain customer, restaurant and rider JWTs from `POST /api/eval/actors` in the dedicated evaluation environment. The request and response examples appear above. Admin tokens use the private bootstrap command. Password login is not part of the current API.
- The dedicated evaluation environment must set `ENABLE_EVAL_HOOKS=true`. Keep that hook disabled on a general public production deployment.


Phase 8 verification passed 54 regression tests and delivered 200/200 and 300/300 orders in clean local workloads. See [Railway deployment](RAILWAY_DEPLOYMENT.md), [evaluator audit](EVALUATOR_AUDIT.md), [performance results](PERFORMANCE.md), and [verification walkthrough](WALKTHROUGH.md). The public repository and Railway deployment require separate approval. No deployment or push has been performed.

The default runtime uses Celery with Redis, a separate maintenance process, PostgreSQL row locks, and Redis-backed request limits. The legacy Streams backend remains available for historical regression coverage. Password registration and login are outside the implemented API. Evaluation JWTs come from the actor hook and the admin bootstrap command.

Run a local workload with `PYTHONPATH=. .venv/bin/python scripts/simulator.py --concurrency 40 --output work/local-200.json`. Run the evaluator workload with `--orders 300 --riders 100 --customers 300 --duration-seconds 120 --drain-seconds 60`. Use `--base-url https://YOUR-API --http-only` to target an authorized remote evaluation environment. HTTP-only mode requires the same private webhook signing secret and cannot verify database invariants or queue state. Use isolated data and enable the actor hook only during controlled evaluation.

Audit the reachable history and publishable working tree with `PYTHONPATH=. .venv/bin/python scripts/audit_secrets.py --worktree`. An optional `--private-env PATH` compares additional privately stored credentials without printing them. Keep private backups and production secrets outside the repository.

Surge-aware radius expansion is optional and disabled by default. Route-aware batching remains deferred. Rider capacity can cover multiple active orders, but route sequencing and detour-aware ETA are not implemented.

