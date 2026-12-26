# Azure evaluator deployment

The evaluator stack runs on one Azure for Students Ubuntu VM in Korea Central. Docker Compose runs FastAPI, the Celery dispatch worker, maintenance, PostgreSQL and Redis. Tailscale Funnel provides public HTTPS at [the API](https://tomato-live-kr.tailf48153.ts.net/). The API binds to host loopback, and PostgreSQL and Redis have no host-published ports. The network security group permits SSH from the operator's current IPv4 /32 only.

## Configuration

The approved VM is Standard_B2ls_v2 with 2 vCPUs, 4 GiB RAM, Ubuntu 24.04 x64, a 64 GiB Standard SSD LRS OS disk and one Standard static public IPv4 address. The VM uses burstable CPU credits. The Azure for Students spending limit remains on. Never upgrade the subscription or enable paid Gemini billing. Use the free Tailscale Personal plan.

The application uses `docker-compose.yml` and `docker-compose.azure.yml`. The override limits database pools and worker concurrency for the VM, binds the API to loopback and leaves migrations to an explicit release step. Containers restart automatically and the named volumes retain PostgreSQL and Redis AOF data across container restarts. A VM or disk loss still requires a separate backup and recovery plan.

## Release procedure

1. Install Docker Engine, Docker Compose v2 and Tailscale from their official sources on Ubuntu.
2. Transfer the audited project and privately provision a `.env` with a strong JWT secret, PostgreSQL password, the assessment's required webhook signing value, `APP_ENV=production`, `ENABLE_EVAL_HOOKS=true`, and the free-tier Gemini key and model. Keep the file mode at 600. Never commit or paste these values.
3. From the project directory run the following commands. The migration must succeed before starting the application.

```sh
sudo docker compose -f docker-compose.yml -f docker-compose.azure.yml config --quiet
sudo docker compose -f docker-compose.yml -f docker-compose.azure.yml build
sudo docker compose -f docker-compose.yml -f docker-compose.azure.yml up -d --wait postgres redis
sudo docker compose -f docker-compose.yml -f docker-compose.azure.yml run --rm --no-deps api migrate
sudo docker compose -f docker-compose.yml -f docker-compose.azure.yml up -d --no-build --wait
sudo tailscale funnel --bg 8000
```

4. Check `/live`, `/ready`, `/docs` and `/tracking-demo` over HTTPS. Funnel requires a personal tailnet with MagicDNS, HTTPS and Funnel enabled. DNS propagation can take several minutes.
5. Run the evaluator checks with the matching webhook secret in the local private environment. Do not print the environment.

```sh
python scripts/verify_deployment.py --base-url https://tomato-live-kr.tailf48153.ts.net
python scripts/simulator.py --base-url https://tomato-live-kr.tailf48153.ts.net --http-only --orders 200 --riders 100 --customers 200 --duration-seconds 60 --concurrency 40 --center-lat 37.7749 --center-lng -122.4194
python scripts/simulator.py --base-url https://tomato-live-kr.tailf48153.ts.net --http-only --orders 300 --riders 100 --customers 300 --duration-seconds 120 --concurrency 40
```

The evaluator hook can mint role tokens and is intentionally enabled for this isolated assessment. Public access exposes it to abuse. Disable the hook when evaluation is complete, and monitor request rates, resource usage and credit consumption during evaluation. HTTP-only simulator runs cannot inspect database invariants. Check the private database separately.

## Cost controls

The published Korea Central rates used for the December 24 estimate were USD 0.052/hour for compute, USD 4.80/month for E6 LRS storage and USD 0.005/hour for the static IPv4. Continuous service through January 31, 2027 is approximately USD 58.4 at those rates, plus the brief East Asia test deployment, disk transactions and any chargeable egress. A USD 15 variable-usage allowance gives a planning estimate of about USD 73.4. These are estimates and can change with traffic and pricing.

The subscription budget is USD 80 with actual-cost notifications at USD 50, 65, 75 and 80. Azure calendar-year budgets reset on January 1. Add December and January consumption when checking the cumulative target. Budget notifications can be delayed and do not stop the VM. The spending limit protects the student-credit ceiling, which is separate from the USD 80 target. Check the [Azure Sponsorships balance](https://www.microsoftazuresponsorships.com/Balance) and Cost Management regularly. The old East Asia test VM and its disk, IP and networking resources were removed after Korea verification.

## Operational checks

Use Azure Monitor for CPU and CPU-credit metrics, and inspect available RAM and disk space on the VM with `free -m` and `df -h /`. Inspect container health with the Compose `ps` command. Public Funnel traffic is bandwidth-limited, so measured public latencies include the relay and client network. Keep backups private and never expose database ports.


## Deployment verification record

## December 25, 2026

Verified on December 25 in Asia/Kolkata. The requested December 26 verification cannot be recorded until that date. A one time local follow-up is scheduled for December 26 to collect fresh evidence if the device and Codex are available.

### Public API and evaluator

The HTTPS smoke script passed 25 checks with zero failures. It checked liveness, readiness, Swagger, the tracking demo, actor creation, role restrictions, order idempotency and conflicting reuse, signed and invalid payment webhooks, replay handling, Celery dispatch, rider acceptance, pickup and delivery. The SSE stream contained snapshot, order status, rider assignment, rider location and ETA events, with zero stream errors.

A separate actor contract request returned HTTP 200 with exactly the required group and item keys and rider capacity 2. The rider offers endpoint returned HTTP 200 with the `offers` key. Invalid actor coordinates and counts returned HTTP 422 with the standard error shape.

### Gemini

Three public support requests returned HTTP 200, `llm_tool_call` and `grounded=true`.

| Tool | Observed endpoint latency |
| --- | --- |
| get_order_eta | 1127.6 ms |
| get_rider_location | 1331.1 ms |
| classify_delay_reason | 1353.0 ms |

These are individual observations. Provider fallback was verified in an earlier isolated test. The free provider quota can change.

### Azure and connectivity

The Azure for Students subscription was Enabled, the subscription spending limit was On, and the Korea Central VM was running. Azure VM instance view reported provisioning succeeded and power running. The separate Resource Health API returned an authentication or authorization error, so its availability state was not independently confirmed.

All five containers were healthy with `unless-stopped` restart policies. PostgreSQL and Redis use named volumes. Tailscale reported Running and Funnel configured. Public HTTPS readiness and the functional smoke test passed. The VM had approximately 2.8 GiB available RAM and 6% root disk usage during the check.

The subscription budget was USD 80 with alerts at USD 50, 65, 75 and 80. The usage query returned 17 records with no numeric costs, and the signed-in sponsorship page did not display a credit balance. Remaining credits and cumulative spend are unverified. Budget alerts do not stop the VM. The earlier planning estimate remains in the cost controls above.

### Repository and submission

The public default branch is `phase8-sanitized-review`. Before this documentation commit, the published branch had 35 commits across four distinct author dates in Asia/Kolkata, December 22 through 25. The committer dates also span those four days. Five genuine development dates are not yet evidenced. No timestamps were changed to satisfy the requirement.

At the time of this rehearsal the old public `main` branch was pending approval for removal. The subsequent backup verification, branch deletion and remaining exposure are recorded in [security audit](../audits/FINAL_SECURITY_AUDIT.md).

Use [the repository](https://github.com/Hrathik007/tomato-live), [live API](https://tomato-live-kr.tailf48153.ts.net), [Swagger](https://tomato-live-kr.tailf48153.ts.net/docs) and [tracking demo](https://tomato-live-kr.tailf48153.ts.net/tracking-demo) for submission. The project overview is in the root README. Submission remains with the project owner.

### Root URL correction

The public base URL previously returned HTTP 404 because the API had no root route. A redirect to `/docs` was added and deployed to the API container. The public root returned 307, following the redirect returned 200, and `/ready` returned 200. All five containers were healthy after the restart. The same redirect was checked on the local Compose API.

## Public verification — December 25, 2026

The public HTTPS smoke test passed 25 checks with zero failures. It covered health and documentation, evaluator actors, authorization, idempotency, signed webhook replay, restaurant transitions, Celery dispatch, rider acceptance, pickup, delivery and SSE snapshot, status, location and ETA events.

Three additional support requests returned grounded llm_tool_call responses. Observed endpoint latencies were 1,433.3 ms for get_order_eta, 1,202.6 ms for get_rider_location and 1,869.1 ms for classify_delay_reason. These are individual observations.

Azure reported the Korea Central VM running with provisioning succeeded and the subscription enabled. The subscription policy reported spending limit On. The USD 80 budget reported current spend of approximately USD 42.66 for its current budget period. This is not a remaining-credit balance. The remaining student-credit balance was not independently verified. Budget notifications do not stop resources.

## Final verification — 2026-12-26 11:03 IST

Public /live, /ready, /docs and /tracking-demo returned HTTP 200. The evaluator smoke test passed 25 checks with zero failures, including signed payment replay, dispatch, delivery and SSE events. Gemini returned grounded llm_tool_call responses for ETA, location and delay classification in 1,249.0 ms, 1,208.9 ms and 1,362.6 ms respectively. The delay request also selected the ETA tool.

Azure reported the subscription enabled, spending limit On and VM running with provisioning succeeded. All five containers were healthy with unless-stopped restart policies. Tailscale reported Running and Funnel was configured. The USD 80 budget reported approximately USD 42.66 current period spend, with alerts at USD 50, 65, 75 and 80. Remaining student credits could not be independently verified. Budget spend does not establish the credit balance.
