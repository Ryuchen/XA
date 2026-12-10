"""Opt-in isolated broker and SQLite file for the real room beat test."""
from .reservation_beat_test_settings import *  # noqa: F403
from .test_isolation import select_celery_beat_schedule

ROOM_COMPLETION_REVIEW_ENABLED = True
ROOM_BOSS_CONFIRMATION_ENABLED = True
ROOM_AUTO_CONFIRMATION_ENABLED = True
ORDER_SETTLEMENT_MODE = 'REPORT_APPROVAL'
CELERY_BEAT_SCHEDULE = select_celery_beat_schedule('auto-confirm-room-orders')
