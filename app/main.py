from __future__ import annotations

import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api import admin, auth, eval as eval_api, orders, payments, riders, support, tracking
from app.config import settings
from app.database import check_db_health, engine
from app.exceptions import register_exception_handlers
from app.logging_config import configure_logging, correlation_id_ctx, get_logger
from app.redis_client import check_redis_health, close_async_redis, close_sync_redis, get_redis_client, worker_heartbeat_key
from app.schemas.common import HealthResponse, ReadinessResponse

configure_logging()
logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    logger.info(
        "Starting Tomato Live API",
        extra={
            "env": settings.app_env,
            "eval_endpoints_enabled": settings.enable_eval_endpoints,
            "llm_configured": bool(settings.llm_api_key and settings.llm_provider),
            "route_batching_enabled": settings.enable_route_batching,
            "surge_dispatch_enabled": settings.enable_surge_dispatch,
        },
    )
    yield
    logger.info("Shutting down Tomato Live API cleanly")
    await close_async_redis()
    close_sync_redis()
    engine.dispose()


app = FastAPI(
    title="Tomato Live API",
    description=(
        "Intelligent Order Dispatch and Real-Time Delivery Tracking Backend "
        "built with FastAPI, PostgreSQL, Redis GEO/PubSub, Celery, SSE, and Grounded AI Tool Calling."
    ),
    version=settings.app_version,
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_url="/openapi.json",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def correlation_and_request_logging_middleware(request: Request, call_next) -> Response:
    corr_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
    token = correlation_id_ctx.set(corr_id)
    start = time.perf_counter()
    try:
        response = await call_next(request)
        duration_ms = (time.perf_counter() - start) * 1000.0
        response.headers["X-Request-ID"] = corr_id
        # Avoid noisy logs on health probes
        if request.url.path not in ("/health", "/ready"):
            logger.info(
                "HTTP request completed",
                extra={
                    "method": request.method,
                    "path": request.url.path,
                    "status_code": response.status_code,
                    "duration_ms": round(duration_ms, 2),
                },
            )
        return response
    finally:
        correlation_id_ctx.reset(token)


register_exception_handlers(app)

# Register API routers
app.include_router(auth.router)
app.include_router(orders.router)
app.include_router(tracking.router)
app.include_router(riders.router)
app.include_router(payments.router)
app.include_router(support.router)
app.include_router(eval_api.router)
app.include_router(admin.router)


@app.get("/", tags=["Health"])
def root() -> dict[str, str]:
    return {
        "service": settings.app_name,
        "version": settings.app_version,
        "docs": "/docs",
        "health": "/health",
        "ready": "/ready",
    }


@app.get("/health", response_model=HealthResponse, tags=["Health"])
def health() -> HealthResponse:
    """Liveness probe indicating the API process is running."""
    return HealthResponse(
        status="ok",
        service=settings.app_name,
        version=settings.app_version,
        timestamp=datetime.now(timezone.utc),
    )


@app.get("/ready", response_model=ReadinessResponse, tags=["Health"])
def ready() -> JSONResponse:
    """Readiness probe verifying PostgreSQL, Redis, and background worker heartbeat."""
    db_ok = check_db_health()
    redis_ok = check_redis_health()
    worker_alive = False
    if redis_ok:
        try:
            r = get_redis_client()
            worker_alive = bool(r.exists(worker_heartbeat_key("worker")) or r.exists(worker_heartbeat_key("beat")))
        except Exception:
            worker_alive = False

    overall_ok = db_ok and redis_ok
    payload = ReadinessResponse(
        status="ready" if overall_ok else "not_ready",
        checks={
            "database": "ok" if db_ok else "error",
            "redis": "ok" if redis_ok else "error",
            "worker_heartbeat": "ok" if worker_alive else "unknown",
        },
        timestamp=datetime.now(timezone.utc),
    )
    return JSONResponse(status_code=200 if overall_ok else 503, content=payload.model_dump(mode="json"))
