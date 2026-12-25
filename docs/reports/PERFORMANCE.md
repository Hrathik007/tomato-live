# Phase 7 performance and reliability

## Method

The local measurements use Python 3.12, Docker Compose on Apple Silicon, PostgreSQL 16 and Redis 7, one API process and two dispatch workers. The simulator uses real HTTP, signed payment webhooks and five-second GPS updates. It polls offers, accepts them, and advances orders through pickup and delivery. Database queries measure READY-to-first-offer and READY-to-assignment using server timestamps; HTTP observations include client queueing and polling delay. Percentiles describe completed observations and do not account for unassigned orders, so read them alongside completion counts.

The matched runs use 300 orders generated over 120 seconds, 100 riders with capacity two, two restaurants, 300 customers, a 60-second drain, a two-second offer poll and client concurrency 40. Each run uses a fresh Compose database and Redis. The baseline is the approved pre-rewrite `7d39534` application with only its initial migration corrected so a fresh database can be created; the optimized run uses the Phase 7 application. Both use the same simulator and local machine. Random routes and scheduling can still vary between runs. These are local observations, not production capacity guarantees.

## Prior measurements and investigation

The Phase 4 report recorded READY-to-assignment p95 **32,677 ms**, p99 **37,409 ms**, 26 expired offers, and one `RemoteProtocolError` on a location request. It completed 300/300 orders with zero recorded duplicate assignments, capacity violations, unauthorized assignments or successful expired accepts. See `docs/reports/data/phase4-dispatch-stress.json`.

A repeat of the old stress harness during Phase 7 produced only 13/300 created orders, 1,104 `ReadTimeout` exceptions and repeated SQLAlchemy pool timeouts in API logs. See `docs/reports/data/phase7-legacy-harness.json`. This run used a different polling/concurrency pattern, so it is a failure investigation, not a matched performance comparison. The old worker locked all nearby rider rows while selecting one. The old API could admit more simultaneous DB work than its pool could serve. Both contributed to contention risk; the observed pool timeouts establish the immediate failure, not a definitive cause for the earlier isolated socket disconnect.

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

The final run reduced the observed assignment p99 by about 84%, while p95 was essentially unchanged and GPS latency increased. GPS latency includes client semaphore wait and the 100-rider burst. The API limit can add queueing during bursts while bounding DB work; the measurements do not isolate its contribution. No `RemoteProtocolError` occurred in either matched run. This does not prove the earlier disconnect cannot recur. Raw reports: `docs/reports/data/phase7-matched-before.json` and `docs/reports/data/phase7-stress.json`. An additional optimized run before the idempotency migration is in `docs/reports/data/phase7-matched-after.json` (assignment p95 4,696 ms, p99 5,936 ms; GPS p95 1,290 ms), illustrating run-to-run variation.

The default 200-order, 100-rider scenario also completed 200/200 deliveries with zero recorded invariant violations or HTTP failures. It used a separate London coordinate cell to avoid interference from the previous run. Assignment p95 was 5,920 ms and p99 6,994 ms; GPS p95 was 2,058 ms at 20.0 successful pings/s. See `docs/reports/data/phase7-default.json`.

## Live Gemini

The local `gemini-3.5-flash-lite` endpoint selected `get_order_eta`, `get_rider_location` and `classify_delay_reason` for the respective questions. All three returned HTTP 200, `llm_tool_call`, and grounded answers. Measured endpoint latencies were 1,492.4 ms, 5,792.6 ms and 2,308.2 ms. The delay example reported the order within the pickup threshold; it did not invent a delay. Sanitized evidence is in `docs/reports/data/phase7-gemini.json`.

## Phase 8 security and deployment

The original evaluator signing value was present in historical Git blobs. It matched the value supplied in the assessment. The exact value is retained privately for evaluator compatibility. The sanitized review branch removed it and historical local database credentials from that branch. The old main branch reference was deleted after backup verification. Historical objects remain accessible by SHA. A private full-history bundle is stored outside the repository. The eight original commit messages and dates were preserved and commit IDs changed.

The audit scans reachable blobs, commit and tag contents, historical environment filenames, and optionally the publishable working tree. It compares locally configured and privately supplied credentials without printing their values. Pattern checks cannot identify every possible unknown secret. No push or deployment has been performed.

The default runtime uses Celery and a separate maintenance process. Local Compose persists PostgreSQL and Redis AOF in named volumes. The historical Railway design used a pre-deploy migration command and private service references. The active Azure deployment and its measured limits are described below. See docs/archive/RAILWAY_DEPLOYMENT.md (historical detail archived privately).

## Phase 8 verification

The isolated two-worker Celery check passed a worker stop/restart recovery, ten duplicate dispatch tasks, ten concurrent idempotent accepts, and delivery. Twelve simultaneous evaluation requests yielded three successes and nine HTTP 429 responses with a successful window reset. The test uses a deliberately low limit of three per two seconds.

Live Gemini selected the expected ETA, rider location and delay tools with grounded `llm_tool_call` responses. Measured endpoint latencies were 4,439.6 ms, 5,650.5 ms and 4,040.0 ms. See [work/phase8-gemini.json](data/phase8-gemini.json). The unreachable-provider check returned a grounded deterministic fallback in 265.3 ms. See [work/phase8-fallback.json](data/phase8-fallback.json).

Fresh PostgreSQL databases were migrated through the current Alembic head during isolated Compose startup. `alembic check` reported no new upgrade operations. The local `/live`, `/ready`, `/docs` and `/openapi.json` endpoints returned 200 with request IDs.

## Phase 8 workload results

The clean runs used the final Celery image with two dispatch workers, one API and one maintenance process on local Apple Silicon Docker Compose. The simulator used 100 riders, capacity two, two restaurants, five-second GPS updates, a two-second offer poll and client concurrency 40. The 200-order run generated orders over 60 seconds with a 60-second drain. The 300-order run generated orders over 120 seconds with a 60-second drain. Separate geographic cells avoided overlap with existing riders. The local database was reused across runs. These runs are not controlled comparisons with the fresh-database Phase 7 benchmark.

| Metric | Phase 8 200 | Phase 8 300 |
| --- | ---: | ---: |
| Created / assigned / delivered | 200 / 200 / 200 | 300 / 300 / 300 |
| READY to first offer p95 / p99 | 1,115 / 1,247 ms | 1,081 / 1,206 ms |
| READY to accepted assignment p95 / p99 | 6,294 / 7,911 ms | 5,091 / 5,483 ms |
| GPS request p50 / p95 / p99 | 889 / 1,591 / 1,835 ms | 870 / 1,719 / 1,913 ms |
| Successful GPS requests per second | 20.0 | 20.0 |
| HTTP exceptions / 5xx / API failures | 0 / 0 / 0 | 0 / 0 / 0 |
| Duplicate / capacity / unauthorized / expired accepts | 0 / 0 / 0 / 0 | 0 / 0 / 0 / 0 |
| Expired offers | 0 | 0 |

The 300-order run ended with zero queued and unacknowledged Celery tasks. The 200-order report uses the older stream-queue diagnostic, which does not measure Celery backlog. Raw clean reports are [200 orders](data/phase8-clean-200.json) and [300 orders](data/phase8-clean-300.json).

Compared with the historical Phase 4 assignment p95 of 32,677 ms and p99 of 37,409 ms, the Phase 8 300-order run recorded 5,091 ms and 5,483 ms. The workloads and harnesses differ. The Phase 7 matched final run recorded 4,182 ms and 5,320 ms, with GPS p95 1,250 ms. Phase 8 recorded higher assignment p95 and GPS p95 in this local run. The measurements do not isolate the impact of Celery, logging, rate limiting or host load. No GPS connection exceptions occurred in the clean runs.

The full isolated regression run passed 54 tests with zero failures. It includes the historical Streams-specific tests and the new real PostgreSQL/Redis surge test. The separate Celery recovery and concurrency check covers the default broker path. The final logging-enabled image also passed the full 54-test regression run in 166.38 seconds. A live order and dispatch smoke test verified structured request, order and job IDs.

## Azure Korea Central public verification — December 24, 2026

The VM used Standard_B2ls_v2, 2 vCPUs and 4 GiB RAM. Public traffic traversed Tailscale Funnel. Results and measurement details are in [the sanitized benchmark report](data/azure-kr-benchmarks.json). The client temporarily used publicly resolved DNS A records while its system resolver retained a negative cache, with normal TLS certificate verification enabled.

| Workload | Delivered | Database READY-to-assigned p95 / p99 | GPS HTTP p95 | Final HTTP failures | Connection retries |
| --- | --- | --- | --- | --- | --- |
| 300 orders, 100 riders, 120 s | 300/300 | 7.32 s / 8.53 s | 2.29 s | 0 | 147 |
| 200 orders, 100 riders, 60 s, isolated area | 200/200 | 9.66 s / 10.73 s | 2.80 s | 0 | 112 |

The first public 300-order attempt had 197 connection errors, created 297 orders and observed 292 assignments. The simulator now retries connection failures before a request is sent, with bounded backoff and a retry count. Certificate failures are never bypassed or retried. The successful run still had transient connection failures, so public network reliability remains a limitation.

A preceding 200-order run in the same geographic area as the 300-order run delivered 200/200, with a database assignment p95 of 38.74 s and p99 of 41.36 s. It had 40 expired offers. Of those, 36 targeted riders assigned in the preceding cohort, whose last locations remained fresh. A geographically isolated repeat had zero expired offers. Separate centers or a wait beyond the location freshness window prevent this test interference.

Private PostgreSQL checks found zero duplicate assignments, capacity violations, unauthorized assignments and successful expired-offer accepts. Five-second VM samples recorded a minimum 2782 MiB available RAM, maximum 3.60 GiB disk used and peak sampled CPU of 60.2%. Azure's one-minute CPU averages ranged from 1.49% to 40.29%, and CPU credits remaining ranged from 60.6 to 65.0 during the observed period. These short tests do not establish long-term capacity.
