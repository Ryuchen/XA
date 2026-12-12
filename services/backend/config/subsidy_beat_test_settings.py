"""Isolated, real Redis/worker/beat verification for VIP subsidy retries."""
from .reservation_beat_test_settings import *  # noqa: F403
from .test_isolation import select_celery_beat_schedule

VIP_SAFE_BOX_SUBSIDY_ENABLED = True
CELERY_BEAT_SCHEDULE = select_celery_beat_schedule(
    'retry-completion-subsidies',
    'confirm-member-consumption',
)
