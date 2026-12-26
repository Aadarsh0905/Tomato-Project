from __future__ import annotations

from app.database import SessionLocal, db_utc_now
from app.logging_config import get_logger
from app.redis_client import get_redis_client, worker_heartbeat_key
from app.repositories import order_repo
from app.services import dispatch_service, location_service
from app.workers.celery_app import celery_app
from app.workers.dispatch_tasks import dispatch_order_task

logger = get_logger(__name__)


@celery_app.task(name="app.workers.maintenance_tasks.expire_offers_task")
def expire_offers_task(batch_size: int = 200) -> dict:
    """Expire overdue PENDING offers, release reserved rider slots, and enqueue re-dispatch."""
    db = SessionLocal()
    try:
        expired = dispatch_service.expire_overdue_offers(db, batch_size=batch_size)
        if expired > 0:
            logger.info("Expired overdue rider offers", extra={"expired_count": expired})
            # Trigger relay quickly for re-dispatch
            dispatch_service.relay_outbox_events(db, batch_size=batch_size)
        return {"expired": expired}
    except Exception as exc:
        db.rollback()
        logger.exception("Offer expiry task failed", extra={"error": str(exc)})
        raise
    finally:
        db.close()


@celery_app.task(name="app.workers.maintenance_tasks.reconcile_dispatch_task")
def reconcile_dispatch_task(batch_size: int = 100) -> dict:
    """Recover READY orders with no active assignment and no pending offer."""
    db = SessionLocal()
    try:
        now = db_utc_now(db)
        order_ids = order_repo.get_ready_unassigned_order_ids(db, now, limit=batch_size)
        for oid in order_ids:
            dispatch_order_task.delay(oid)
        return {"enqueued": len(order_ids)}
    except Exception as exc:
        db.rollback()
        logger.exception("Dispatch reconciliation task failed", extra={"error": str(exc)})
        raise
    finally:
        db.close()


@celery_app.task(name="app.workers.maintenance_tasks.cleanup_stale_riders_task")
def cleanup_stale_riders_task() -> dict:
    """Remove riders inactive for >= RIDER_OFFLINE_SECONDS from Redis GEO & last-seen ZSET."""
    removed = location_service.cleanup_stale_riders()
    if removed > 0:
        logger.info("Cleaned up stale riders from Redis GEO", extra={"removed_count": removed})
    return {"removed": removed}


@celery_app.task(name="app.workers.maintenance_tasks.worker_heartbeat_task")
def worker_heartbeat_task() -> dict:
    """Publish worker/scheduler liveness heartbeat in Redis for /ready and /api/admin/metrics."""
    from app.config import settings

    ttl = max(30, int(settings.beat_heartbeat_interval_seconds * 3))
    r = get_redis_client()
    r.set(worker_heartbeat_key("worker"), "alive", ex=ttl)
    r.set(worker_heartbeat_key("beat"), "alive", ex=ttl)
    return {"status": "alive"}


@celery_app.task(name="app.workers.maintenance_tasks.reconcile_rider_counters_task")
def reconcile_rider_counters_task() -> dict:
    """Verify and repair any drifted Rider active/reserved counters."""
    db = SessionLocal()
    try:
        result = dispatch_service.reconcile_rider_capacity_counters(db)
        return result
    except Exception as exc:
        db.rollback()
        logger.exception("Rider counter reconciliation failed", extra={"error": str(exc)})
        raise
    finally:
        db.close()
