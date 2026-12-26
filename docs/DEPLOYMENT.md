# Deployment Guide – Tomato Live

Tomato Live requires **three application processes** plus **PostgreSQL** and **Redis**:
1. **API server**: `uvicorn app.main:app --host 0.0.0.0 --port $PORT --proxy-headers --forwarded-allow-ips='*'`
2. **Celery worker**: `celery -A app.workers.celery_app:celery_app worker --loglevel=info --concurrency=4 -Q dispatch,maintenance,default`
3. **Celery beat**: `celery -A app.workers.celery_app:celery_app beat --loglevel=info --schedule=/tmp/celerybeat-schedule`

## Deploy on Render (Blueprint)

A ready-to-use Blueprint is provided in [`render.yaml`](../render.yaml).

1. Push this repository to GitHub.
2. In Render Dashboard: **New → Blueprint** → select your repository.
3. Fill in secret environment variables prompted by Render:
   - `PAYMENT_WEBHOOK_SECRET=whsec_aiopen_r2_test`
   - `LLM_PROVIDER=openai` (or `groq` / `gemini` / `openrouter`)
   - `LLM_API_KEY=<your-api-key>`
   - `LLM_MODEL=<model-name>`
4. Render provisions PostgreSQL 16, Redis 7 (`maxmemoryPolicy: noeviction`), `tomato-live-api` (with `preDeployCommand: alembic upgrade head`), `tomato-live-worker`, and `tomato-live-beat`.
5. Wait for all services to become healthy, then verify:
   ```bash
   python scripts/smoke_test.py --base-url https://<your-service>.onrender.com
   ```

## Deploy on Railway

[`railway.json`](../railway.json) configures Dockerfile builds and health checks.

1. Create a new Railway project with managed **PostgreSQL** and **Redis**.
2. Add **three services** from the same GitHub repo:
   - `api`: Pre-deploy `alembic upgrade head`, start `uvicorn app.main:app --host 0.0.0.0 --port $PORT --proxy-headers --forwarded-allow-ips='*'`
   - `worker`: Start `celery -A app.workers.celery_app:celery_app worker --loglevel=info --concurrency=4 -Q dispatch,maintenance,default`
   - `beat`: Start `celery -A app.workers.celery_app:celery_app beat --loglevel=info --schedule=/tmp/celerybeat-schedule`
3. Share environment variables across all three services:
   - `DATABASE_URL=${{Postgres.DATABASE_URL}}`
   - `REDIS_URL=${{Redis.REDIS_URL}}`
   - `CELERY_BROKER_URL=${{Redis.REDIS_URL}}`
   - `CELERY_RESULT_BACKEND=${{Redis.REDIS_URL}}`
   - `JWT_SECRET=<strong-random-32+-byte-secret>`
   - `ENABLE_EVAL_ENDPOINTS=true` (set to `false` after evaluation!)
   - `PAYMENT_WEBHOOK_SECRET=whsec_aiopen_r2_test`
   - `LLM_PROVIDER`, `LLM_API_KEY`, `LLM_MODEL`
4. Generate a public domain for `api` and verify `/docs`, `/health`, `/ready`, and `scripts/smoke_test.py`.

## SSE Reverse Proxy Notes

`GET /api/orders/{id}/track` sends:
- `Cache-Control: no-cache, no-transform`
- `Connection: keep-alive`
- `X-Accel-Buffering: no`
This prevents Nginx/Render/Railway from buffering SSE frames.
