"""Isolated broker and channel layer for a cross-process timeout test."""
from .order_timeout_worker_test_settings import *  # noqa: F403
from .test_isolation import redis_channel_layers, require_loopback_redis_url

_channel_url = require_loopback_redis_url(
    'XA_TIMEOUT_REALTIME_REDIS_URL',
    'Timeout realtime test requires a password-protected loopback Redis',
)
CHANNEL_LAYERS = redis_channel_layers(_channel_url, prefix='xa_timeout_worker_realtime')
