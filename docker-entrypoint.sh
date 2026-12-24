#!/bin/sh
set -eu
case "${1:-api}" in
  api) exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}" --timeout-keep-alive 15 --timeout-graceful-shutdown 30 --no-access-log ;;
  worker) exec celery -A app.celery_app:celery_app worker --loglevel=INFO --concurrency="${CELERY_CONCURRENCY:-2}" --prefetch-multiplier=1 ;;
  maintenance) exec python -m app.maintenance ;;
  migrate) exec alembic upgrade head ;;
  *) exec "$@" ;;
esac
