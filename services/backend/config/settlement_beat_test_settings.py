"""Isolated broker and file database for the real settlement scheduler test."""
from .reservation_beat_test_settings import *  # noqa: F403
from .test_isolation import select_celery_beat_schedule

# Keep the real 60-second schedule and task; exclude unrelated periodic jobs.
CELERY_BEAT_SCHEDULE = select_celery_beat_schedule('confirm-member-consumption')
