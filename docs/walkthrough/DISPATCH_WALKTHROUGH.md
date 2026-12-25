# Dispatch and tracking walkthrough

## Order to assignment

1. A customer creates an order with an idempotency key. The signed payment webhook marks payment successful. The restaurant moves the order to ACCEPTED and READY.
2. The READY transaction also inserts a dispatch.ready outbox event. The maintenance process relays committed events to Celery through Redis. If publishing succeeds but the database commit fails, the event can be published again.
3. The Celery task calls make_offer in a database transaction. It locks the order, checks for an existing pending offer and searches Redis GEO near the delivery point. Freshness, previous offers and available capacity filter candidates.
4. The worker locks a candidate rider with SKIP LOCKED and rechecks active assignments and unexpired pending offers. It creates a pending offer with a 30-second deadline using the database clock.
5. The rider lists their offers and accepts through the protected endpoint. The handler locks the order, offer and rider in that order. It checks expiry after acquiring locks, verifies location freshness and capacity, and records the assignment in the same transaction.
6. The maintenance process expires offers and schedules retries. A delivered or cancelled order releases its active assignment.

## Why concurrent workers are safe

Two workers processing the same order contend on the order row. The later worker sees the committed offer or assignment. Different orders targeting one rider contend on the rider row and recheck capacity under the lock. Database constraints provide additional protection against duplicate active assignments and pending offers.

An expired offer returns a conflict. Repeating a successful acceptance by the assigned rider is idempotent. Redis is the candidate index and message transport, while PostgreSQL is authoritative for assignment state.

## Code to inspect

- [Order transitions, webhook and acceptance](../../app/main.py)
- [Candidate selection, locks and expiry](../../app/dispatch.py)
- [Outbox relay](../../app/worker.py)
- [Maintenance and retry scheduling](../../app/maintenance.py)
- [Celery tasks](../../app/celery_app.py)
- [Atomic GPS updates](../../app/location.py)
- [Data model and constraints](../../app/models.py)
- [ETA calculation](../../app/eta.py)
- [Authorized AI tools](../../app/ai/tools.py)

## Tracking and support

Rider GPS updates atomically refresh Redis location and last-seen data. Authenticated SSE subscribers receive a snapshot and subsequent order, location and ETA events through Redis Pub/Sub. Reconnecting clients receive a new snapshot. Pub/Sub does not replay missed events.

ETA uses adjusted geographic distance and configured speed, with handling time before pickup. It does not model live traffic or multi-order route sequencing. Gemini selects an allowlisted tool, and the backend checks order access and renders answers from recorded facts. Provider failure uses deterministic fallback.

## Verification

Run the isolated integration suite with `PYTHONPATH=. .venv/bin/python scripts/run_integration.py`. See the [evaluator audit](../audits/EVALUATOR_AUDIT.md) and [performance report](../reports/PERFORMANCE.md) for historical results, including the limits of public HTTP-only testing. The [Azure guide](../deployment/AZURE_DEPLOYMENT.md) contains deployment verification.
