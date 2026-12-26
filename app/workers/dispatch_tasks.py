from __future__ import annotations

from typing import Optional

from app.database import SessionLocal
from app.logging_config import get_logger
from app.redis_client import METRICS_QUEUE_FAILURES_KEY, get_redis_client, worker_heartbeat_key
from app.services import dispatch_service
from app.workers.celery_app import celery_app

logger = get_logger(__name__)


def _touch_worker_heartbeat() -> None:
    try:
        get_redis_client().set(worker_heartbeat_key("worker"), "alive", ex=30)
    except Exception:
        pass


@celery_app.task(
    name="app.workers.dispatch_tasks.dispatch_order_task",
    bind=True,
    max_retries=5,
    default_retry_delay=2,
)
def dispatch_order_task(self, order_id: str, dispatch_cycle: Optional[int] = None) -> dict:
    """
    Asynchronously dispatch a READY order to the nearest eligible online rider.
    Safe against duplicate deliveries via PostgreSQL row locks and partial unique indexes.
    """
    _touch_worker_heartbeat()
    db = SessionLocal()
    try:
        result = dispatch_service.dispatch_order(db, order_id=order_id, dispatch_cycle=dispatch_cycle)
        logger.info("Dispatch task completed", extra={"order_id": order_id, "result_status": result.get("status")})
        return result
    except Exception as exc:
        db.rollback()
        try:
            get_redis_client().incr(METRICS_QUEUE_FAILURES_KEY, 1)
        except Exception:
            pass
        logger.exception("Dispatch task failed", extra={"order_id": order_id, "error": str(exc)})
        raise self.retry(exc=exc, countdown=min(30, 2 ** self.request.retries))
    finally:
        db.close()


@celery_app.task(name="app.workers.dispatch_tasks.relay_outbox_events_task")
def relay_outbox_events_task(batch_size: int = 100) -> dict:
    """Relay pending OutboxEvent rows into Celery dispatch tasks using SKIP LOCKED."""
    _touch_worker_heartbeat()
    db = SessionLocal()
    try:
        published = dispatch_service.relay_outbox_events(db, batch_size=batch_size)
        return {"published": published}
    except Exception as exc:
        db.rollback()
        logger.exception("Outbox relay failed", extra={"error": str(exc)})
        raise
    finally:
        db.close()
