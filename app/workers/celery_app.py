from __future__ import annotations

import ssl

from celery import Celery
from kombu import Queue

from app.config import settings
from app.logging_config import configure_logging

configure_logging()

_broker_url = settings.effective_celery_broker_url
_backend_url = settings.effective_celery_result_backend

_ssl_conf = {}
if _broker_url.startswith("rediss://"):
    _ssl_conf["broker_use_ssl"] = {"ssl_cert_reqs": ssl.CERT_REQUIRED}
if _backend_url.startswith("rediss://"):
    _ssl_conf["redis_backend_use_ssl"] = {"ssl_cert_reqs": ssl.CERT_REQUIRED}

celery_app = Celery(
    "tomato_live",
    broker=_broker_url,
    backend=_backend_url,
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
            "schedule": max(1.0, settings.beat_outbox_interval_seconds),
        },
        "expire-overdue-offers": {
            "task": "app.workers.maintenance_tasks.expire_offers_task",
            "schedule": max(1.0, settings.beat_expire_interval_seconds),
        },
        "reconcile-ready-orders": {
            "task": "app.workers.maintenance_tasks.reconcile_dispatch_task",
            "schedule": max(2.0, settings.beat_reconcile_interval_seconds),
        },
        "cleanup-stale-riders": {
            "task": "app.workers.maintenance_tasks.cleanup_stale_riders_task",
            "schedule": max(5.0, settings.beat_cleanup_interval_seconds),
        },
        "worker-heartbeat": {
            "task": "app.workers.maintenance_tasks.worker_heartbeat_task",
            "schedule": max(5.0, settings.beat_heartbeat_interval_seconds),
        },
        "reconcile-rider-counters": {
            "task": "app.workers.maintenance_tasks.reconcile_rider_counters_task",
            "schedule": max(15.0, settings.beat_counters_interval_seconds),
        },
    },
    **_ssl_conf,
)
