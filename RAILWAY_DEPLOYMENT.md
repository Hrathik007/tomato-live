# Railway deployment guide

This project is prepared for Railway using one Docker image and separate services. No Railway deployment or GitHub publication has been performed.

## Services

Create a Railway project with PostgreSQL and Redis services, then add three services from this repository. Use the repository root and Dockerfile for each. Keep PostgreSQL and Redis on the private network. Name the application services API, Dispatch, and Maintenance.

| Service | Start command | Release / health settings |
| --- | --- | --- |
| API | `/app/docker-entrypoint.sh api` | Pre-deploy command `/app/docker-entrypoint.sh migrate`; health check path `/ready` |
| Dispatch | `/app/docker-entrypoint.sh worker` | No public domain or HTTP health check |
| Maintenance | `/app/docker-entrypoint.sh maintenance` | No public domain or HTTP health check; run one replica |
| PostgreSQL | Railway PostgreSQL template | Private connection and persistent volume |
| Redis | Railway Redis template | Private connection; enable persistent storage and AOF where supported |

Generate a public domain only for API. Railway supplies `PORT` to the API. The entrypoint binds to it and handles termination through the application processes. The API pre-deploy command applies migrations before the new release starts. Do not put migrations in the API start command. Run a controlled migration release before scaling replicas, and review migration compatibility with the previous release. Maintenance handles outbox delivery, offer expiry, stale locations and recovery. Dispatch workers use late acknowledgments and PostgreSQL locks for safe repeated tasks.

## Variables

Use the actual Railway service names in reference variables. The examples below assume `Postgres` and `Redis`. Set references on all three application services, and share secret variables privately through Railway variable references or shared variables.

| Variable | Services | Value |
| --- | --- | --- |
| `DATABASE_URL` | All three | `${{Postgres.DATABASE_URL}}` |
| `REDIS_URL` | All three | `${{Redis.REDIS_URL}}` |
| `APP_ENV` | All three | `production` |
| `DISPATCH_BACKEND` | All three | `celery` |
| `JWT_SECRET` | All three | Strong private random value, at least 32 characters |
| `WEBHOOK_SECRET` | All three | Private evaluator-required signing secret |
| `ENABLE_EVAL_HOOKS` | API | `false` for public service; `true` only for controlled evaluation |
| `AI_ENABLED` | API | `true` when live provider is configured, otherwise `false` |
| `AI_PROVIDER` | API | `openai_compatible` |
| `AI_API_KEY` | API | Private Gemini API key |
| `AI_BASE_URL` | API | `https://generativelanguage.googleapis.com/v1beta/openai` |
| `AI_MODEL` | API | A tool-capable Gemini model available to your key |
| `DB_POOL_SIZE` | All three | Start with `16` per process and size against database limits |
| `DB_MAX_OVERFLOW` | All three | Start with `8` per process |
| `CELERY_CONCURRENCY` | Dispatch | Start with `2` |
| `RATE_LIMIT_ENABLED` | API | `true` |
| `RATE_LIMIT_PER_MINUTE` | API | `600` |
| `RATE_LIMIT_LOCATION_PER_MINUTE` | API | `120` |
| `RATE_LIMIT_SUPPORT_PER_MINUTE` | API | `30` |
| `RATE_LIMIT_EVAL_PER_MINUTE` | API | `120` |
| `RATE_LIMIT_WINDOW_SECONDS` | API | `60` |

Generate a JWT secret privately with a password manager or Python's `secrets.token_urlsafe(48)`. Never paste secrets into Git, build arguments, screenshots or logs. Railway database URLs using `postgres://` or `postgresql://` are normalized to the psycopg driver. Local Compose additionally needs `POSTGRES_PASSWORD`, which Railway does not need when using its supplied connection URL.

## Evaluation and security

The actor hook issues JWTs for arbitrary requested actors. Exposing it publicly allows anyone to create accounts and exercise their permissions. Use a separate evaluation environment with controlled access and disposable data, then disable the hook. The default application setting is disabled. Configure the exact assessment webhook signing value privately for evaluator compatibility. Rotate other credentials if exposure is suspected. The support provider receives only the data supplied by the grounded tools; review provider privacy settings before production use.

## Release checks

1. Configure private references and secrets, then deploy the API with its pre-deploy migration command.
2. Deploy Dispatch and Maintenance using the same revision. Confirm the worker connects to Redis and the maintenance process runs.
3. Check `/live`, `/ready`, `/docs` and a protected endpoint with an authorized token. Readiness checks PostgreSQL and Redis connectivity.
4. Verify a signed payment, dispatch offer, rider acceptance, and SSE stream through the public domain. SSE sends no-cache and buffering-control headers and heartbeats. Confirm proxy timeouts on the actual deployment.
5. Monitor database connection usage across API replicas and Celery child processes, Redis memory and persistence, queue backlog, failed tasks and request IDs. Use private network endpoints for services.

Railway pre-deploy commands, start commands, and health checks are described in the [Railway deployment documentation](https://docs.railway.com/deployments/pre-deploy-command), [start command documentation](https://docs.railway.com/deployments/start-command), and [health check documentation](https://docs.railway.com/deployments/healthchecks). The guide has been prepared locally. Railway provisioning, proxy behavior, billing limits and actual cloud deployment remain unverified.

## Current deployment

The active evaluator deployment uses Azure for Students and Tailscale Funnel. See [AZURE_DEPLOYMENT.md](AZURE_DEPLOYMENT.md) for the verified configuration and cost controls. The Railway instructions above remain a reference.
