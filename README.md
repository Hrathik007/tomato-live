# Tomato Live

## 1. Project Overview

Tomato Live is a FastAPI backend for restaurant orders, rider dispatch and live delivery tracking. It coordinates payment confirmation, restaurant preparation, rider offers and customer updates. PostgreSQL stores durable state, while Redis supports location lookup, task delivery and live events.

## 2. Live Deployment

- [API base](https://tomato-live-kr.tailf48153.ts.net/) · [Swagger UI](https://tomato-live-kr.tailf48153.ts.net/docs)
- [Tracking demo](https://tomato-live-kr.tailf48153.ts.net/tracking-demo) · [Readiness](https://tomato-live-kr.tailf48153.ts.net/ready)

The evaluation stack runs on an Azure VM with Tailscale Funnel for public HTTPS. Availability depends on VM health, student credits and service uptime.

## 3. Technology Stack

FastAPI, Python 3.12, Pydantic, SQLAlchemy, Alembic, PostgreSQL, Redis, Celery, Docker Compose and an OpenAI-compatible Gemini provider.

## 4. Key Features

| Status | Features |
| --- | --- |
| Implemented | JWT role and ownership checks, idempotent orders, signed payment webhooks, transactional dispatch, 30-second offers, Redis GEO, SSE tracking, ETA and grounded AI support |
| Implemented | Rate limiting, maintenance and recovery, health checks, evaluator actors and workload simulator |
| Optional | Surge-radius expansion when enabled |
| Unimplemented | Password registration/login and multi-order route batching |

## 5. System Architecture

~~~mermaid
flowchart LR
    C[Customer / restaurant / rider] --> API[FastAPI]
    API --> PG[(PostgreSQL)]
    API --> R[(Redis)]
    M[Maintenance] --> PG
    M --> R
    R --> W[Celery dispatch worker]
    W --> PG
    W --> R
    API --> AI[Gemini or grounded fallback]
~~~

READY and its outbox event commit together. Maintenance relays committed events to Celery. Redis provides candidate locations and messaging, while PostgreSQL locks and constraints protect assignment state. See [ARCHITECTURE.md](ARCHITECTURE.md) for the data model and sequences.

## 6. Local Setup

Prerequisites are Docker with Compose and, for host-side tests, Python 3.12.

~~~sh
cp -n .env.example .env
# Edit .env privately before starting.
docker compose up --build --wait
~~~

Open [local Swagger](http://localhost:8000/docs). Compose runs migrations before the API starts. Stop with `docker compose down` to retain named volumes.

For Python tooling

~~~sh
python3.12 -m venv .venv
.venv/bin/python -m pip install -e '.[dev]'
~~~

## 7. Environment Variables

See [.env.example](.env.example) for the complete variable list. Keep the actual .env private.

| Variables | Purpose |
| --- | --- |
| POSTGRES_PASSWORD, DATABASE_URL | Database access. Compose sets the container database URL from the password. |
| REDIS_URL | Redis connection for locations, messaging and rate limits |
| JWT_SECRET, JWT_EXPIRE_MINUTES | JWT signing and lifetime |
| WEBHOOK_SECRET, WEBHOOK_TIMESTAMP_TOLERANCE_SECONDS | Payment signature verification and timestamp tolerance |
| ENABLE_EVAL_HOOKS | Enables evaluator actor creation. Disabled by default in application settings. |
| AI_ENABLED, AI_PROVIDER, AI_API_KEY, AI_BASE_URL, AI_MODEL | Optional provider configuration |
| DISPATCH_BACKEND, SURGE_DISPATCH_ENABLED | Dispatch backend and optional surge expansion |

Set private database and JWT credentials and the assessment's required webhook signing value before use. Configure the matching database URL for host-run Python. Enable evaluator hooks only for isolated evaluation. Never commit keys or tokens.

## 8. API Endpoints

| Method | Endpoint | Purpose | Authorization |
| --- | --- | --- | --- |
| GET | /live, /ready, /health | Process and dependency health | None |
| GET | /docs, /tracking-demo | Swagger and tracking page | None |
| POST | /api/eval/actors | Create evaluator identities | None when enabled |
| POST | /api/orders | Create or replay an order | Customer JWT and Idempotency-Key |
| GET | /api/orders/{order_id} | Read order | Authorized actor JWT |
| POST | /api/payments/webhook | Confirm payment | X-Signature |
| POST | /api/orders/{order_id}/status | Transition order | Authorized role and ownership |
| POST | /api/riders/{rider_id}/location | Update GPS | Matching rider JWT |
| GET | /api/riders/{rider_id}/offers | List pending offers | Matching rider JWT |
| POST | /api/riders/{rider_id}/offers/{offer_id}/accept | Accept an offer | Matching rider JWT |
| GET | /api/orders/{order_id}/track | Stream tracking events | Authorized actor JWT |
| POST | /api/support/ask | Ask grounded support questions | Authorized actor JWT |
| GET | /api/admin/delays/classify | Summarize active delay signals | Admin JWT |

## 9. Authentication and Evaluator Test Actors

The evaluator hook accepts the following JSON at `POST /api/eval/actors` with no bearer token when enabled.

~~~json
{"riders":1,"restaurants":1,"customers":1,"near":{"lat":12.9716,"lng":77.5946},"rider_capacity":2}
~~~

The response has `riders`, `restaurants` and `customers` arrays. Rider entries contain `id`, `token` and `capacity`. Restaurant and customer entries contain `id` and `token`. Counts range from 0 to 500 per role, and capacity from 1 to 20. Coordinates use latitude and longitude bounds.

Use the corresponding token as `Authorization: Bearer <token>`. The server verifies the JWT and loads the actor's role from PostgreSQL. Admins are provisioned privately with `python -m app.bootstrap_admin`; the hook does not create admins. There is no password login endpoint.

## 10. Order Lifecycle and Rider Dispatch

Create an order with `restaurant_id`, `total`, `currency` and `delivery` containing `lat` and `lng`. The customer supplies an `Idempotency-Key`. Repeating the same request returns the original response; changing the payload with the same key returns 409.

The payment webhook verifies HMAC-SHA256 over the timestamp, a period and the exact request bytes. The `X-Signature` format is `t=<timestamp>,v1=<digest>`. The server checks timestamp tolerance, amount, event identity and order state. Identical event replays are acknowledged.

The restaurant moves the paid order through ACCEPTED and READY. READY writes the outbox event in the same transaction. Celery selects a nearby fresh rider using Redis GEO. PostgreSQL locks the order and selected rider and rechecks capacity, including pending offers. Acceptance locks the order, offer and rider, then checks the database clock and capacity. Offers expire after 30 seconds. The assigned rider marks PICKED_UP and DELIVERED, releasing capacity on delivery.

## 11. Live Tracking and ETA

Subscribe to the tracking endpoint with `Accept: text/event-stream` and a bearer token. The stream sends a snapshot followed by status, location and ETA updates. Reconnection receives a fresh snapshot. ETA uses geographic distance, a road factor, average speed and pickup handling time before pickup. It does not use live traffic.

## 12. AI Customer Support

Send `order_id` and `question` to `POST /api/support/ask`. Gemini can select authorized tools for status, location, ETA, timeline and delay classification. The backend validates scope and renders answers from retrieved facts. The response identifies `llm_tool_call` or `deterministic_fallback`. Provider failures and quota limits can trigger fallback.

## 13. Testing and Performance Results

Run the isolated integration suite with real PostgreSQL and Redis

~~~sh
PYTHONPATH=. .venv/bin/python scripts/run_integration.py
~~~

The final isolated regression run recorded 56 passing tests. The December 24 Azure workloads delivered 200/200 and 300/300 orders with 100 riders. Database READY-to-assigned p95 was 9.66 s and 7.32 s respectively. The public runs required connection retries. See [performance results](docs/reports/PERFORMANCE.md) for methodology, failed attempts and invariant checks.

## 14. Known Limitations and Trade-offs

The deployment uses one VM. Redis Pub/Sub does not replay missed events. ETA does not sequence multiple deliveries. Public evaluator hooks can mint role tokens and must remain isolated to evaluation. The webhook test value is unsuitable for real payments. Free provider quotas and cloud credits affect availability. The measured workloads do not establish sustained daily capacity.

## 15. AI Usage Disclosure

Codex assisted with implementation, debugging, tests, documentation and deployment verification. [AI_USAGE.md](AI_USAGE.md) records the assistance, measured results and limitations.

## 16. Additional Technical Documentation

- [Dispatch walkthrough](docs/walkthrough/DISPATCH_WALKTHROUGH.md)
- [Evaluator compatibility audit](docs/audits/EVALUATOR_AUDIT.md)
- [Azure deployment and verification](docs/deployment/AZURE_DEPLOYMENT.md)
- [Security audit](docs/audits/FINAL_SECURITY_AUDIT.md)
