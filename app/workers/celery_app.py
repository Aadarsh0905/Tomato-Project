from __future__ import annotations

from celery import Celery
from kombu import Queue

from app.config import settings
from app.logging_config import configure_logging

configure_logging()

celery_app = Celery(
    "tomato_live",
    broker=settings.effective_celery_broker_url,
    backend=settings.effective_celery_result_backend,
    include=[
        "app.workers.dispatch_tasks",
        "app.workers.maintenance_tasks",
    ],
)

celery_app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone="UTC",
    enable_utc=True,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    broker_connection_retry_on_startup=True,
    result_expires=3600,
    task_default_queue="default",
    task_queues=(
        Queue("dispatch"),
        Queue("maintenance"),
        Queue("default"),
    ),
    task_routes={
        "app.workers.dispatch_tasks.dispatch_order_task": {"queue": "dispatch"},
        "app.workers.dispatch_tasks.relay_outbox_events_task": {"queue": "dispatch"},
        "app.workers.maintenance_tasks.*": {"queue": "maintenance"},
    },
    beat_schedule={
        "relay-outbox-events": {
            "task": "app.workers.dispatch_tasks.relay_outbox_events_task",
            "schedule": 1.0,
        },
        "expire-overdue-offers": {
            "task": "app.workers.maintenance_tasks.expire_offers_task",
            "schedule": 1.0,
        },
        "reconcile-ready-orders": {
            "task": "app.workers.maintenance_tasks.reconcile_dispatch_task",
            "schedule": 3.0,
        },
        "cleanup-stale-riders": {
            "task": "app.workers.maintenance_tasks.cleanup_stale_riders_task",
            "schedule": 10.0,
        },
        "worker-heartbeat": {
            "task": "app.workers.maintenance_tasks.worker_heartbeat_task",
            "schedule": 5.0,
        },
        "reconcile-rider-counters": {
            "task": "app.workers.maintenance_tasks.reconcile_rider_counters_task",
            "schedule": 30.0,
        },
    },
)
