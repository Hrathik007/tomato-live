# Assessment requirement checklist

Source: the original Tomato Live brief supplied with the project. See [EVALUATOR_AUDIT.md](EVALUATOR_AUDIT.md) for route details and [PERFORMANCE.md](PERFORMANCE.md) for measured workloads.

| Requirement | Status and evidence |
| --- | --- |
| Public repository, README and architecture | Public repository with the sanitized implementation as default. The old branch reference was deleted after backup verification. |
| Live independent service and OpenAPI | Azure VM and Tailscale Funnel. Public /live, /ready, /docs and /tracking-demo returned 200 on December 25 and the final rehearsal repeated the checks. Future availability depends on credits and service uptime. |
| M1 JWT roles, validation and errors | Actor JWT verification and role and ownership checks in app/auth.py and app/main.py. Pydantic validation and common error handlers. Admin bootstrap is private. |
| M2 State machine and idempotency | Legal transitions, paid acceptance, cancellation rules and customer scoped request hashes. Public replay and conflicting replay verified. |
| M3 Rider locations and offline detection | Redis GEO, atomic updates and 60 second freshness cleanup. Integration coverage in tests/test_phase3_locations.py. |
| M4 Dispatch and capacity | Celery on Redis, transactional outbox, PostgreSQL locks and unique indexes, 30 second offers. Historical 300 order workload and private invariant checks passed. |
| M5 Live tracking and ETA | Authorized SSE snapshot and live location, status and ETA updates. Public lifecycle smoke check passed. |
| M6 Payment webhook | HMAC over timestamp and raw body, replay and amount checks. Exact evaluator signing value retained in private deployment configuration. Public invalid, valid and duplicate checks passed. |
| M7 Grounded AI support | Authorized tool calls and evidence based delay classification. Public Gemini ETA, location and delay calls verified on December 25. Provider fallback verified previously in an isolated API instance. |
| G1 Dispatch race tests | Real PostgreSQL and Redis integration suites, including concurrent accepts and expiration. |
| G2 Simulator | 200 orders and 100 moving riders supported. Public 200 and 300 order workloads previously completed with zero final failures after connection retries. |
| Bonus | Rate limiting and optional surge radius expansion implemented. Two order route batching is not implemented. |
| Exact evaluator hooks | POST /api/eval/actors uses riders, restaurants, customers, near and rider_capacity and returns the required token groups. GET rider offers and signed payment webhook preserve the required routes. |
| Documentation | README, architecture, performance, AI usage, deployment guide and evaluator audit present. |
| Repository timing and commit history | Created December 22, after the brief unlock date. Published commits span December 22 to 25 in Asia/Kolkata. The brief asks for five genuine dates, which is not yet evidenced. |
| Submission | Prepare the public repository URL, live API URL and three line summary in SUBMISSION.md. Submission remains with the project owner. |

## Limits and open items

The brief calls for secure hashing of stored passwords. This project stores no passwords and does not implement password login. The original required API contract does not specify a password login route. Evaluator actors supply JWTs.

The old main branch reference was deleted, but historical objects remain accessible by SHA. See [FINAL_SECURITY_AUDIT.md](FINAL_SECURITY_AUDIT.md). The remaining Azure credit balance was not independently confirmed. Budget alerts are delayed and do not stop resources.
