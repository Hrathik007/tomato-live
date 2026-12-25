# Final deployment and submission rehearsal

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

The subscription budget was USD 80 with alerts at USD 50, 65, 75 and 80. The usage query returned 17 records with no numeric costs, and the signed-in sponsorship page did not display a credit balance. Remaining credits and cumulative spend are unverified. Budget alerts do not stop the VM. The earlier planning estimate remains in [AZURE_DEPLOYMENT.md](AZURE_DEPLOYMENT.md).

### Repository and submission

The public default branch is `phase8-sanitized-review`. Before this documentation commit, the published branch had 35 commits across four distinct author dates in Asia/Kolkata, December 22 through 25. The committer dates also span those four days. Five genuine development dates are not yet evidenced. No timestamps were changed to satisfy the requirement.

At the time of this rehearsal the old public `main` branch was pending approval for removal. The subsequent backup verification, branch deletion and remaining exposure are recorded in [FINAL_SECURITY_AUDIT.md](FINAL_SECURITY_AUDIT.md).

Use [the repository](https://github.com/Hrathik007/tomato-live), [live API](https://tomato-live-kr.tailf48153.ts.net), [Swagger](https://tomato-live-kr.tailf48153.ts.net/docs) and [tracking demo](https://tomato-live-kr.tailf48153.ts.net/tracking-demo) for submission. The three line summary is in [SUBMISSION.md](SUBMISSION.md). Submission remains with the project owner.

### Root URL correction

The public base URL previously returned HTTP 404 because the API had no root route. A redirect to `/docs` was added and deployed to the API container. The public root returned 307, following the redirect returned 200, and `/ready` returned 200. All five containers were healthy after the restart. The same redirect was checked on the local Compose API.
