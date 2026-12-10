"""Three disposable databases: independent control and two store schemas."""
from .migration_test_settings import *  # noqa: F403
from .test_isolation import sqlite_memory_databases, store_isolation_settings

DATABASES = sqlite_memory_databases('default', 'store_a', 'store_b')
globals().update(store_isolation_settings(('store_a', 'store_b')))
ISOLATED_CONTROL_PLANE = True
