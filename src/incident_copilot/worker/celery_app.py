"""Celery app — Redis broker/backend, concurrency 1 (protects RAM + free quotas)."""

from __future__ import annotations

from celery import Celery

from ..config import get_settings

_settings = get_settings()

celery_app = Celery(
    "incident_copilot",
    broker=_settings.redis_url,
    backend=_settings.redis_url,
)
celery_app.conf.update(
    task_track_started=True,
    worker_concurrency=1,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    broker_connection_retry_on_startup=True,
)
celery_app.autodiscover_tasks(["incident_copilot.worker"])
