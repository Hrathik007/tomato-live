# Final security and deployment audit

## December 25, 2026

The public default branch is `phase8-sanitized-review`. The old `main` branch was deleted with the owner’s approval after the private backup was restored and verified. Its historical commits contained the assessment webhook signing value and a historical local database credential in example configuration. The evaluator signing value is required by the brief and remains configured privately for compatibility. It is a known test value and must not be reused for real payments.

A fresh mirror contained two branches and no tags. GitHub returned zero pull requests and no secret scanning alerts. An additional content scan compared private configuration values and checked common credential patterns. The only deployed value matching public history was the required evaluator signing value on old main. No deployed JWT, database password or Gemini key matched. Pattern scans cannot prove that unknown credentials never existed.

The historical local database password also matched the local project configuration. It was rotated in the existing local PostgreSQL role and the ignored local environment file. The local Compose services were refreshed and healthy. A connection from the API container accepted the new password and rejected the old password. The cloud database password and evaluator signing value were unchanged.

## Backup and preservation

The private full history bundle passed Git bundle verification and contains the old main tip. The earlier prepublication bundle also verified. The old main has 23 commits. All 23 commits match a sanitized commit by author date and subject. Differences across those mapped snapshots are confined to five historical files: .env.example, README.md, alembic.ini, app/config.py and scripts/simulate.py. The full original Git objects remain in the private backup. Keep the backup private.

## Cleanup and remaining exposure

The private remote-history bundle was restored into a separate directory and passed `git fsck --full`. Its tip matched the old remote main, and all 23 original commit dates and subjects were present in the sanitized history. The old remote main reference was then deleted. The sanitized branch remains the default.

A fresh mirror after deletion contained one branch and no tags. Its Git objects passed fsck and the configured secret scan found zero findings across 233 blobs and 37 commits. An unauthenticated GitHub API request for the old commit SHA still returned HTTP 200. Removing the branch does not remove cached objects, forks or existing clones. The historical local database password was rotated earlier. The required evaluator webhook value is a public test value and remains in use for assessment compatibility.

No force push or rewrite of the sanitized history was performed. GitHub's sensitive data removal guidance explains the limits of removing references and when support can assist. Keep the private backup secure.

## Live verification

The isolated local PostgreSQL and Redis regression suite passed 56 tests with zero failures in 185.17 seconds. The public HTTPS smoke test passed 25 of 25 checks, covering readiness, docs, actor creation, role restrictions, order idempotency, signed and replayed webhooks, Celery dispatch, acceptance, delivery and SSE location and ETA events. Three public Gemini requests returned grounded native tool calls for ETA, rider location and delay, at 3941.9 ms, 2415.0 ms and 3977.6 ms respectively.

All five containers were healthy with `unless-stopped` restart policies. PostgreSQL and Redis use named volumes. Tailscale reported its backend running and Funnel configured. The deployment is independent of the laptop.

## Azure credit verification

The subscription API reported Enabled and spending limit On. The $80 budget has notifications at $50, $65, $75 and $80. Azure budget periods reset annually and alerts do not stop the VM. The signed-in sponsorship balance page reported no active sponsorship, and the usage query returned no numeric costs. The remaining credit balance is unverified. Check the balance in the correct subscription account before relying on the planning estimate in [docs/deployment/AZURE_DEPLOYMENT.md](../deployment/AZURE_DEPLOYMENT.md). No paid service was enabled.

## Public exposure and availability

Evaluator hooks intentionally issue role tokens without authentication. Rate limiting bounds requests, but does not prevent abuse. Keep the deployment isolated and monitor usage. The public webhook test value provides evaluator compatibility and is unsuitable for production payments. Continued availability through January 31 depends on credit balance, VM health, Tailscale and provider quotas.

The repository was created on December 22, 2026. The published history spans four distinct author dates, December 22 to 25. The December 25 rehearsal verified these dates in Asia/Kolkata. The brief asks for commits across five days. Keep any further work and its dates genuine.
