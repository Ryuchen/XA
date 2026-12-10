"""Two disposable databases; all business logic and migrations execute normally."""
from .migration_test_settings import *  # noqa: F403
from .test_isolation import sqlite_memory_databases, store_isolation_settings

DATABASES = sqlite_memory_databases('default', 'store_b')
globals().update(store_isolation_settings(('store_b',)))
