"""Three disposable databases: independent control and two store schemas."""
from .multitenant_test_settings import *  # noqa: F403
from .test_isolation import sqlite_memory_databases

DATABASES = sqlite_memory_databases('default', 'store_a', 'store_b')
STORE_DATABASE_ALIASES = ('store_a', 'store_b')
ISOLATED_CONTROL_PLANE = True
