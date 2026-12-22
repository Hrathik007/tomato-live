# Tomato Live

Order dispatch and live delivery tracking API for a single-city food delivery service. The API and dispatch worker are separate processes from the same image. PostgreSQL owns durable order/assignment state; Redis handles rider GEO lookup, the dispatch stream, and live fan-out.

## Run locally

Requirements: Python 3.12 and Docker Desktop with Compose. On Apple Silicon, Docker Desktop runs the Compose services in its Linux/arm64 VM.

```sh
cp .env.example .env
docker compose up --build
```

The API is at `http://localhost:8000`; interactive OpenAPI is at [`/docs`](http://localhost:8000/docs). Compose enables the evaluator actor hook and sets the required webhook secret from `.env.example`. Change `JWT_SECRET` before exposing a deployment. For an existing database, schema updates run with `alembic upgrade head` before API startup. To stop: `docker compose down`; persisted local data stays in named volumes. Use `docker compose down -v` only when you intend to erase local data.

For local Python development, create `.venv` with Python 3.12, activate it, then run `python -m pip install -e '.[dev]'`. The Compose API and worker override database/Redis hostnames to `postgres` and `redis`; host-run Python uses the localhost URLs from `.env.example`.

Run the Phase 1 black-box checks against the running Compose stack with `source .venv/bin/activate && pytest tests/test_phase1_runtime.py -v`. These checks require the evaluation hook to be enabled in `.env`.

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

The service rejects bad signatures, timestamps outside five minutes, mismatched amounts, and invalid state. A payment event ID is stored once; duplicate delivery is acknowledged without repeating the state transition.

## API flow

1. A customer creates an order using `POST /api/orders` with `Idempotency-Key`. The order remains `PLACED` until a valid payment webhook arrives.
2. A successful payment changes it to `ACCEPTED`. The restaurant changes it to `READY` with `POST /api/orders/{id}/status`.
3. The API writes a dispatch message to Redis Streams. The worker selects the nearest online rider with capacity and creates a 30-second offer. The rider can inspect offers and accept one. On timeout, dispatch excludes that rider and offers the order to the next candidate.
4. Riders send `POST /api/riders/{id}/location` pings (typically every five seconds). Customers subscribe with `GET /api/orders/{id}/track` using `Accept: text/event-stream` and a Bearer JWT. Events include order snapshots, state, rider coordinates and a straight-line ETA estimate.
5. The assigned rider advances the order through `PICKED_UP` and `DELIVERED`.

All error responses use `{"error":{"code":"...","message":"...","details":...}}`. `/health` checks PostgreSQL and Redis. Support answers at `POST /api/support/ask` use the persisted order and location through the named `fetch_order` and `classify_delay` tool functions. They return a grounded answer or say when data is missing; there is no live LLM dependency. Admin ops can read `/api/admin/delays/classify`.

## Feature status

- Implemented: JWT bearer auth and customer/restaurant/rider/admin role checks; request validation; legal order state transitions; idempotent order creation; signed and replay-safe payment events; latest-location storage and Redis GEO radius queries; offline exclusion after 60 seconds; queued dispatch with 30-second expiring offers; capacity checks serialized on the rider row; SSE tracking with ETA; grounded customer support and ops delay classification; OpenAPI docs.
- Deployment: Docker Compose provides PostgreSQL, Redis, API, and an independent dispatch worker. Alembic owns schema versioning.
- Simulator: `python scripts/simulate.py` creates 200 paid orders, 100 riders and sends moving rider pings. It is a load/demo harness, not a benchmark report.
- Challenge hook: `POST /api/eval/actors` must be enabled with `ENABLE_EVAL_HOOKS=true` in the challenge deployment.

### Verification log

- Code and route contract reviewed against the challenge brief.
- Docker build, database migrations, HTTP flows, and simulator were not run in this workspace: Docker and GitHub CLI are unavailable here.

## AI usage log

AI assistance was used to draft the service structure, API implementation, docs, and simulator. The support path is deterministic and grounded in PostgreSQL/Redis facts; it does not send customer data to an external model or invent order state. The challenge submission owner should review and understand every file before publishing.

## Deployment notes

Deploy the `api` and `dispatch-worker` commands as separate long-running processes using the same image, with managed PostgreSQL and Redis. Set environment variables from `.env.example`; keep `JWT_SECRET` private and set `WEBHOOK_SECRET` to the exact value supplied in the assessment instructions for challenge verification. Run migrations once as a release step. Use HTTPS at the ingress, configure proxy buffering off for SSE, and scale API replicas independently. Keep the dispatch worker consumer group shared. Redis GEO contains latest rider positions; PostgreSQL keeps one latest ping per rider, not a 5-second history table.

## Repository checklist

Before submission, create/push this project to the public repository required by the challenge, verify the live URL from an incognito session, and replace the development JWT secret. No production credentials are committed here.

