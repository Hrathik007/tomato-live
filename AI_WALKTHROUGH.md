# 20 minute Tomato Live interview walkthrough

Use this as a rehearsal guide for the AI interview. Explain the decisions in your own words and open the named files when asked. Use disposable evaluator actors for the demo. Keep tokens and environment values out of the conversation.

## 0 to 2 minutes · Problem and flow

Tomato Live receives paid food orders, dispatches a nearby available rider and streams tracking updates to the customer. The evaluator can create temporary actors through `POST /api/eval/actors` and use the returned JWTs. Start at [Swagger](https://tomato-live-kr.tailf48153.ts.net/docs) and the [tracking demo](https://tomato-live-kr.tailf48153.ts.net/tracking-demo).

Explain the lifecycle from PLACED through ACCEPTED, READY, PICKED_UP and DELIVERED. Payment must succeed before restaurant acceptance. Cancellation is restricted by actor and state.

## 2 to 5 minutes · Architecture and data

Open [ARCHITECTURE.md](ARCHITECTURE.md), [app/models.py](app/models.py) and [app/main.py](app/main.py). PostgreSQL stores orders, offers, assignments, events and idempotency keys. Redis stores current GPS and freshness, carries Celery tasks and fans out tracking events. The maintenance process relays the outbox, expires offers and recovers waiting orders.

Explain why READY and the outbox record commit together. A crash after publishing can cause a duplicate task, so the worker checks the database under locks. The outbox is durable while Redis Pub/Sub is transient.

## 5 to 9 minutes · Concurrency

Open [app/dispatch.py](app/dispatch.py), the offer acceptance handler in [app/main.py](app/main.py), and the assignment constraints in [app/models.py](app/models.py).

Walk through two workers trying to dispatch the same order. Both need the order row lock. The winner creates a pending offer; the other sees that offer. A partial unique index also enforces one pending offer per order. Different orders targeting the same rider serialize on the rider row. Capacity includes active assignments and unexpired pending offers, and is checked again under that lock.

Explain the order → offer → rider lock order on acceptance. The database clock is checked after locks are acquired. An expired offer is rejected and maintenance can trigger another dispatch. A replay by the winning rider is idempotent. A partial unique index protects active assignments per order.

## 9 to 12 minutes · GPS, SSE and ETA

Open [app/location.py](app/location.py), [app/tracking.py](app/tracking.py) and [app/eta.py](app/eta.py). Pings update Redis GEO and freshness atomically. A rider becomes offline after 60 seconds without a ping. Dispatch uses nearest-first GEO results around the delivery point, then checks freshness and capacity.

The authorized stream sends a snapshot followed by Redis Pub/Sub updates. A reconnect gets current state. ETA uses adjusted Haversine distance and a configured speed, with pickup handling before pickup. It has no live traffic or multi-order route sequencing.

## 12 to 15 minutes · AI support

Open [app/ai/agent.py](app/ai/agent.py), [app/ai/tools.py](app/ai/tools.py) and [app/ai/delay_classifier.py](app/ai/delay_classifier.py). The model can select allowlisted native tools for status, location, ETA, timeline and delay reasons. The tools recheck access to the order. The backend renders answers from retrieved facts and uses deterministic fallback if the provider fails.

A fresh public verification returned HTTP 200 and `llm_tool_call` for ETA, rider location and delay questions. Observed endpoint times were 3941.9 ms, 2415.0 ms and 3977.6 ms respectively. These are individual observations. See [AI_USAGE.md](AI_USAGE.md) for assistance disclosure.

## 15 to 18 minutes · Tests and performance

Open [EVALUATOR_AUDIT.md](EVALUATOR_AUDIT.md), [PERFORMANCE.md](PERFORMANCE.md) and [tests/test_phase4_dispatch.py](tests/test_phase4_dispatch.py). The latest public smoke check passed 25 of 25, including signed webhook replay, role restrictions, order lifecycle and SSE events. Historical public runs delivered 200 of 200 and 300 of 300 orders. The 300-order run used 100 riders over 120 seconds and recorded a 7.32 second database dispatch p95. Connection retries were needed. Overlapping cohorts previously increased latency.

Describe the private invariant checks and the limits of HTTP-only testing. Do not claim a short workload proves sustained production capacity.

## 18 to 20 minutes · Deployment and limitations

Open [AZURE_DEPLOYMENT.md](AZURE_DEPLOYMENT.md) and [docker-compose.azure.yml](docker-compose.azure.yml). Five services run on one Azure for Students VM. Tailscale Funnel terminates public HTTPS; the API binds to loopback and the databases stay private. Named volumes persist database data across container restarts. A VM or disk loss still needs a backup and recovery plan.

The spending limit is enabled. Budget alerts are configured, and current remaining credit balance could not be verified from the signed-in sponsorship page. Single VM failure, relay latency, free Gemini quotas and publicly enabled evaluator hooks are limitations. The assessment hook can issue role tokens and is intended for the isolated evaluation deployment. Explain that route batching is not implemented and optional surge dispatch and rate limiting are available.

Close with the security cleanup status in [FINAL_SECURITY_AUDIT.md](FINAL_SECURITY_AUDIT.md).
