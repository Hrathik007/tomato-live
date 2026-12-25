# Technical interview questions and answers

These answers refer to the current code. Rehearse them with the relevant files open.

1. **How do two workers avoid dispatching the same order?** In `make_offer` in `app/dispatch.py`, both lock the order row. The second sees the pending offer. A partial unique index on pending offers is an additional database guard.
2. **How is rider capacity protected?** Dispatch and acceptance lock the rider row. Under that lock, `active_load` counts active assignments and unexpired pending offers. Dispatch requires a free slot and acceptance rejects a load above capacity.
3. **What if an accept arrives after 30 seconds?** The handler in `app/main.py` checks `clock_timestamp()` after acquiring locks. Expired offers are rejected with 409 and can trigger redispatch.
4. **Why use the database clock?** A request can wait for a lock. A timestamp captured before the wait could incorrectly admit an expired offer.
5. **What if the winning rider repeats acceptance?** The handler returns the existing successful assignment without inserting another ledger entry.
6. **What happens when a worker crashes after enqueueing?** The outbox can publish twice if the process fails before marking a row published. Order locks and pending-offer checks make duplicate dispatch safe.
7. **Why use an outbox?** READY and the dispatch event commit in one transaction. Maintenance relays committed events to Celery on Redis and recovers waiting work.
8. **How do you choose the nearest rider?** Redis GEOSEARCH returns candidates in distance order around the delivery point. Freshness and capacity filters narrow the list. The worker locks an eligible rider and rechecks capacity.
9. **How do GPS writes scale?** `app/location.py` updates Redis GEO, metadata and last seen in one Lua script. The hot path avoids a PostgreSQL write per ping.
10. **How do you mark riders offline?** Server time tracks the last ping. Maintenance removes stale entries after the configured 60 second window and publishes offline tracking events.
11. **Why SSE?** Customers mainly receive updates. `app/tracking.py` and the stream handler send snapshots and updates over HTTP. The client uses authenticated fetch streaming for bearer headers.
12. **What happens after a disconnect?** The client reconnects and receives a fresh snapshot. Redis Pub/Sub does not replay missed messages.
13. **How is ETA calculated?** `app/eta.py` uses Haversine distances, a road factor and a configured speed. Before pickup it includes the restaurant leg and handling time. Missing location data yields no ETA.
14. **How does order idempotency work?** The key is scoped to the customer and paired with a request hash and response snapshot. The same request returns the stored response; a changed payload returns 409.
15. **How is a payment webhook authenticated?** The handler verifies HMAC-SHA256 over timestamp, a dot and the raw request body, checks the timestamp window and validates amount and event identity. Exact replays are acknowledged.
16. **Who can move an order forward?** The restaurant controls ACCEPTED and READY after payment. The assigned rider controls PICKED_UP and DELIVERED. Cancellation has separate actor and state rules.
17. **How do JWT roles work?** `app/auth.py` verifies HS256 and expiry, loads the actor from PostgreSQL and checks the stored role. Resource ownership is checked separately.
18. **How do evaluators obtain tokens?** The enabled actor hook creates actors and returns JWTs in the required response shape. The hook defaults off. Admins use a private bootstrap command.
19. **Is there a password login?** There is no password registration or login endpoint and no stored password. The assessment requires JWT roles and secure password storage if passwords are used.
20. **How does the AI avoid inventing status?** `app/ai/tools.py` provides authorized order facts. `app/ai/agent.py` validates tool use and renders answers from backend facts. Unsupported or unavailable provider responses use deterministic fallback.
21. **What does a live model call prove?** The support response reports `llm_tool_call` and the selected tool. ETA, location and delay were each verified against Gemini through the public endpoint.
22. **What is the delay classifier based on?** Recorded status timestamps, payment, offers, assignment and location freshness are compared with configured thresholds. It reports evidence and can return UNKNOWN.
23. **What happens when Redis fails?** Readiness fails, rate limiting fails closed, and tracking streams terminate or report unavailability. Current GPS and live Pub/Sub depend on Redis availability.
24. **How was concurrency verified?** The integration suites exercise real PostgreSQL and Redis, competing accepts and expiration. Historical private database checks found zero duplicate assignments, capacity violations, unauthorized assignments or successful expired accepts.
25. **What do the benchmark numbers mean?** The public 300 order run delivered all orders with a 7.32 second database dispatch p95. It included connection retries. An overlapping cohort produced much higher latency, so the workload and measurement window matter.
26. **What limits deployment reliability?** One VM is a single failure domain. Volumes survive container restarts and container restart policies are enabled. Disk loss requires recovery from a separate backup.
27. **Which bonus features exist?** Redis rate limiting and optional surge radius expansion are implemented. Two order route batching is deferred.
28. **What would you improve for production?** Add separate backups and restore drills, redundant infrastructure, monitoring, stronger operational controls for actor issuance and traffic aware routing. Those are future work.
