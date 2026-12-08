"""Real MySQL regression DB, with no shared cache, notifications, tasks or media."""
import tempfile
from .fronted_acceptance_settings import *  # noqa: F403
from .test_isolation import in_memory_channel_layers, plain_isolated_cache

CELERY_BROKER_URL = 'memory://'
CELERY_RESULT_BACKEND = 'cache+memory://'
CHANNEL_LAYERS = in_memory_channel_layers()
CACHES = plain_isolated_cache()
_media = tempfile.TemporaryDirectory(prefix='xa-fronted-mysql-test-')
MEDIA_ROOT = _media.name
