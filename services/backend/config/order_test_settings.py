import os

if os.environ.get('XA_ORDER_TEST_MYSQL') == '1':
    from .mysql_test_settings import *  # noqa: F403
else:
    from .migration_test_settings import *  # noqa: F403

from .test_isolation import isolated_temp_media_root, plain_in_memory_isolation

globals().update(plain_in_memory_isolation(cache_location='xa-isolated-order-tests'))
MEDIA_ROOT = isolated_temp_media_root('xa-order-tests-')
