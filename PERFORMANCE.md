# Phase 7 performance and reliability

## Method

The local measurements use Python 3.12, Docker Compose on Apple Silicon, PostgreSQL 16 and Redis 7, one API process and two dispatch workers. The simulator uses real HTTP, signed payment webhooks and five-second GPS updates. It polls offers, accepts them, and advances orders through pickup and delivery. Database queries measure READY-to-first-offer and READY-to-assignment using server timestamps; HTTP observations include client queueing and polling delay. Percentiles describe completed observations and do not account for unassigned orders, so read them alongside completion counts.

The matched runs use 300 orders generated over 120 seconds, 100 riders with capacity two, two restaurants, 300 customers, a 60-second drain, a two-second offer poll and client concurrency 40. Each run uses a fresh Compose database and Redis. The baseline is the approved `7d39534` application with only its initial migration corrected so a fresh database can be created; the optimized run uses the Phase 7 application. Both use the same simulator and local machine. Random routes and scheduling can still vary between runs. These are local observations, not production capacity guarantees.

## Prior measurements and investigation

The Phase 4 report recorded READY-to-assignment p95 **32,677 ms**, p99 **37,409 ms**, 26 expired offers, and one `RemoteProtocolError` on a location request. It completed 300/300 orders with zero recorded duplicate assignments, capacity violations, unauthorized assignments or successful expired accepts. See `work/phase4-dispatch-stress.json`.

A repeat of the old stress harness during Phase 7 produced only 13/300 created orders, 1,104 `ReadTimeout` exceptions and repeated SQLAlchemy pool timeouts in API logs. See `work/phase7-legacy-harness.json`. This run used a different polling/concurrency pattern, so it is a failure investigation, not a matched performance comparison. The old worker locked all nearby rider rows while selecting one. The old API could admit more simultaneous DB work than its pool could serve. Both contributed to contention risk; the observed pool timeouts establish the immediate failure, not a definitive cause for the earlier isolated socket disconnect.

Changes: lock only the selected eligible rider and recheck capacity under that lock; bound DB-backed HTTP requests and database connections; keep support requests on a separate limit; set Redis connection timeouts and increase server keep-alive while the simulator retires idle connections before the server does. The simulator schedules GPS against a fixed cadence and waits at the end of the run. The mandatory offer lifetime remains exactly 30 seconds. Expiration is still checked against the database clock after locks are acquired.

## Matched benchmark

The approved application and final Phase 7 application each completed 300/300 orders. The final run includes the idempotency response snapshot migration.

| Metric | Approved code | Final Phase 7 run |
| --- | ---: | ---: |
| READY to assignment p50 | 2,424 ms | 2,588 ms |
| READY to assignment p95 | 4,116 ms | 4,182 ms |
| READY to assignment p99 | 33,668 ms | 5,320 ms |
| GPS request p50 | 456 ms | 617 ms |
| GPS request p95 | 841 ms | 1,250 ms |
| GPS request p99 | 1,161 ms | 1,481 ms |
| GPS throughput | 20.0/s | 20.0/s |
| HTTP exceptions / 5xx | 0 / 0 | 0 / 0 |
| Duplicate / capacity / unauthorized / expired accepts | 0 / 0 / 0 / 0 | 0 / 0 / 0 / 0 |

The final run reduced the observed assignment p99 by about 84%, while p95 was essentially unchanged and GPS latency increased. GPS latency includes client semaphore wait and the 100-rider burst. The API limit can add queueing during bursts while bounding DB work; the measurements do not isolate its contribution. No `RemoteProtocolError` occurred in either matched run. This does not prove the earlier disconnect cannot recur. Raw reports: `work/phase7-matched-before.json` and `work/phase7-stress.json`. An additional optimized run before the idempotency migration is in `work/phase7-matched-after.json` (assignment p95 4,696 ms, p99 5,936 ms; GPS p95 1,290 ms), illustrating run-to-run variation.

The default 200-order, 100-rider scenario also completed 200/200 deliveries with zero recorded invariant violations or HTTP failures. It used a separate London coordinate cell to avoid interference from the previous run. Assignment p95 was 5,920 ms and p99 6,994 ms; GPS p95 was 2,058 ms at 20.0 successful pings/s. See `work/phase7-default.json`.

## Live Gemini

The local `gemini-3.5-flash-lite` endpoint selected `get_order_eta`, `get_rider_location` and `classify_delay_reason` for the respective questions. All three returned HTTP 200, `llm_tool_call`, and grounded answers. Measured endpoint latencies were 1,492.4 ms, 5,792.6 ms and 2,308.2 ms. The delay example reported the order within the pickup threshold; it did not invent a delay. Sanitized evidence is in `work/phase7-gemini.json`.

## Security and deployment limits

`python scripts/audit_secrets.py` scans blobs reachable from all Git refs for credential patterns and exact configured local secrets without printing values. On this repository it found **four historical blobs** containing the configured webhook value, including an earlier source default, example and documentation. The current tracked tree contains no configured webhook or Gemini key. The local JWT value matches a documented development placeholder; replace it with a private random value before deployment. The historical webhook value must be treated as exposed: coordinate rotation with the evaluator if permitted, and obtain approval for any history cleanup. History has not been rewritten and nothing has been pushed. The audit exits nonzero while the historical finding remains. Pattern scans cannot detect every possible secret.

Local Compose persists PostgreSQL and Redis AOF in named volumes and checks dependency readiness. API startup applies migrations; for multiple production replicas run migrations once as a release step. `/live` checks the process and `/ready` checks dependencies. Configure private environment secrets, TLS, SSE proxy buffering, backups, Redis durability and connection limits in the target platform. Railway deployment, failover, sustained city scale and production security have not been verified. Redis Streams replace Celery and the worker runs maintenance; see `EVALUATOR_AUDIT.md` for assessment differences.

A fresh database reached `0005_idempotency_response (head)`, and `alembic check` reported no new upgrade operations. `/live` and `/ready` returned HTTP 200 and Redis returned PONG. The new idempotency snapshot applies to newly created keys; older keys have no original snapshot and retain the previous replay behavior.

## Regression verification

`PYTHONPATH=. .venv/bin/python scripts/run_integration.py` completed with **53 passed, 0 failed** (exit 0). The isolated Compose suite exercises real HTTP, PostgreSQL and Redis, including concurrent idempotency, offer acceptance, capacity, expiry, worker recovery, SSE and the original-response replay check. Tests deliberately stop services only in the disposable project.
