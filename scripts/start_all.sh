#!/usr/bin/env sh
set -eu

# Run database migrations once before starting processes
echo "[start_all] Running Alembic migrations..."
alembic upgrade head

WORKER_CONCURRENCY="${CELERY_WORKER_CONCURRENCY:-2}"
PORT_NUM="${PORT:-8000}"

echo "[start_all] Starting Celery worker (concurrency=${WORKER_CONCURRENCY})..."
celery -A app.workers.celery_app:celery_app worker \
  --loglevel=info \
  --concurrency="${WORKER_CONCURRENCY}" \
  -Q dispatch,maintenance,default &
WORKER_PID=$!

echo "[start_all] Starting Celery beat scheduler..."
celery -A app.workers.celery_app:celery_app beat \
  --loglevel=info \
  --schedule=/tmp/celerybeat-schedule &
BEAT_PID=$!

cleanup() {
  echo "[start_all] Shutting down child processes..."
  kill "${WORKER_PID}" "${BEAT_PID}" 2>/dev/null || true
  wait "${WORKER_PID}" "${BEAT_PID}" 2>/dev/null || true
}
trap cleanup INT TERM

echo "[start_all] Starting FastAPI server on port ${PORT_NUM}..."
uvicorn app.main:app \
  --host 0.0.0.0 \
  --port "${PORT_NUM}" \
  --proxy-headers \
  --forwarded-allow-ips='*' &
API_PID=$!

wait "${API_PID}"
EXIT_CODE=$?
cleanup
exit "${EXIT_CODE}"
