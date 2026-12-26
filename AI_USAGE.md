# AI usage and verification

## Assistance

Codex assisted with implementation, architecture review, tests, debugging, documentation and deployment operations. The assistance included writing and revising API handlers, database migrations, dispatch and tracking code, simulator tooling and AI support integration. The project owner directed the work, supplied assessment constraints and approvals, and handled private account authentication and configuration.

The repository includes AI-assisted work. The owner should be able to explain and review the implementation and its limitations during the assessment. No claim of unaided authorship is made.

## Runtime verification

AI-assisted work was checked with real HTTP requests, PostgreSQL, Redis and Docker Compose. Historical integration runs included failures that led to fixes in locking, idempotency, worker recovery and test isolation. The final isolated regression run recorded 56 passing tests. The Azure 200- and 300-order runs delivered all orders, with transient connection retries. These are measured runs, not a capacity guarantee.

Gemini was used through the OpenAI-compatible provider for native tool selection. ETA, rider location and delay questions returned grounded llm_tool_call responses in the public verification. An isolated provider-unavailable check returned deterministic_fallback. The backend validates tool scope and renders answers from application facts. Provider quotas and availability can change.

See [performance methodology and results](docs/reports/PERFORMANCE.md), [evaluator coverage](docs/audits/EVALUATOR_AUDIT.md) and [Azure verification](docs/deployment/AZURE_DEPLOYMENT.md).

## Security and limits

Private credentials were kept outside the published configuration. A historical local database credential was rotated after discovery. The assessment's required webhook test value remains in private deployment configuration and is unsuitable for real payments. Historical Git objects may remain accessible by SHA. The [security audit](docs/audits/FINAL_SECURITY_AUDIT.md) records the exposure and scan limitations.

The evaluator hook can issue role tokens and is intended for the isolated assessment. The single-VM deployment, public relay, free-tier provider and credit balance limit availability. Budget alerts do not stop the VM. No claim of guaranteed uptime or production payment security is made.

## Public verification — December 25, 2026

Codex ran the deployed HTTP smoke test and native Gemini checks. The smoke test passed 25 checks with zero failures. All three support requests selected the expected native tool and returned grounded results. Azure reported the VM running and the spending limit on. The remaining credit balance could not be independently confirmed. See the [deployment verification record](docs/deployment/AZURE_DEPLOYMENT.md).

## Final verification — 2026-12-26 11:03 IST

Codex ran the public evaluator smoke test and Gemini tool checks. The smoke test passed 25/25. All three support requests returned grounded native tool calls. Azure and private operational checks confirmed VM and container health, Tailscale connectivity and spending protection. The remaining credit balance was unverified. See the [deployment verification record](docs/deployment/AZURE_DEPLOYMENT.md).
