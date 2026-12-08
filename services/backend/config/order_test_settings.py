import os
import tempfile

if os.environ.get('XA_ORDER_TEST_MYSQL') == '1':
    from .mysql_test_settings import *  # noqa: F403
else:
    from .migration_test_settings import *  # noqa: F403

from .test_isolation import in_memory_channel_backend, in_memory_channel_layers, plain_isolated_cache

CELERY_BROKER_URL = 'memory://'
CELERY_RESULT_BACKEND = 'cache+memory://'
STORE_CHANNEL_LAYER = in_memory_channel_backend()
CHANNEL_LAYERS = in_memory_channel_layers()
CACHES = plain_isolated_cache(location='xa-isolated-order-tests')
_test_media = tempfile.TemporaryDirectory(prefix='xa-order-tests-')
MEDIA_ROOT = _test_media.name
