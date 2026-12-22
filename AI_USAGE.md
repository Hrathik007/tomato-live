# AI usage record

- AI assistance drafted and reviewed the Tomato Live backend, project documentation, simulator, and this implementation plan.
- This phase aligned the evaluation-hook environment variable with the assessment contract while retaining the older variable as a compatibility alias.
- Phase 1 actual verification: Python 3.12.16 `.venv` dependency installation succeeded; Docker Desktop 4.103.0, Linux/arm64 engine 29.10.2, and Compose 5.8.1 started; PostgreSQL 16 and Redis 7 reported healthy; migration `0001_initial` applied; `/health` and `/docs` each returned HTTP 200; hook-off HTTP request returned 404 with the standard error format; `pytest tests/test_phase1_runtime.py -v` finished 3 passed, 0 failed. Tests cover env default/aliases, exact actor response keys, customer/restaurant/rider/admin JWT authorization, rider capacity persistence, Redis GEO start coordinate, location ingestion, and invalid-coordinate errors.
- A first test run had 1 failure caused by overly strict exact-string comparison against Redis GEO's quantized coordinates; tolerance-based coordinate assertions fixed the test and the full suite then passed.
- Known limitations outside Phase 1: the current worker uses Redis Streams rather than Celery; support is deterministic rather than connected to an LLM; dispatch race integration tests and live deployment remain future work.

The project owner should review and understand the implementation before submission.
